"""R21 Micro-Pilot Core 2-Leg Execution Engine (FortunaSK Leg 1 x NikeSK Leg 2).

Orchestrates:
- Strict allowed-pair gate (ONLY 2-leg ``FortunaSK`` Leg 1 x ``NikeSK`` Leg 2, PREMATCH).
- ``WholeEuroAlloc`` exact rational/integer-cent stake solver (<= ``max_stake_eur`` <= 15 EUR,
  0 float drift; preserves exact cents on capped Leg 1 fills via ``fit_fixed``).
- ``allow_unverified_pilot`` override (permits ``unverified`` settlement/identity ONLY for
  ``FortunaSK x NikeSK`` while STRICTLY HARD-BLOCKING known ``INCOMPATIBLE`` settlement and
  mismatched/conflicting/expired event or team identity; NEVER weakens Scanner/Inspector).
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

import logging
import math
import re
import secrets
import time
import unicodedata
from collections.abc import Callable, Mapping
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

from .. import arbitrage, identity, settlement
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
    fit_fixed,
    parse_price_fraction,
    worst_net_cents,
)
from .journal import (
    BalanceDeltaInsufficientError,
    ExecutionError,
    ExecutionJournal,
    ExecutionState,
    StornoConfirmationError,
    recover_all_inflight,
)
from .pilot_audit import AuditAttemptSession, PilotAuditStore, format_utc_iso, generate_attempt_id
from .pilot_contracts import (
    CRITICAL_HALT_ANOMALIES,
    NullPilotLedgerBridge,
    NullPilotTelegramNotifier,
    PILOT_BOOKMAKERS,
    PILOT_HARD_DAILY_LIMIT,
    PILOT_HARD_MAX_STAKE_EUR,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PILOT_MIN_STAKE_EUR,
    PilotAdapterAnomalyError,
    PilotAnomalyCode,
    PilotAttemptResult,
    PilotAttemptStatus,
    PilotBookmakerAdapter,
    PilotCancelResult,
    PilotCancelStatus,
    PilotConflictError,
    PilotGateDecision,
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
    SessionHealthResult,
    adapt_kwarg_adapter,
    format_eur_exact,
    is_pilot_env_live_allowed,
    require_finite_ts,
    sanitize_pilot_text,
    validate_pilot_bookmaker,
)
from .pilot_store import PilotStore
from .policy import EventIdentity, ExecutionPolicy, LegQuote, bratislava_local_dt
from .state_machine import ExecutionStateMachine
from .storno import canonical_bookmaker, evaluate_storno_window, select_leg_order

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
        "sport",
        "sporting",
        "atletico",
        "de",
        "del",
        "la",
        "el",
        "al",
        "the",
    }
)
_EVENT_SPLIT_RE = re.compile(r"\s+(?:-|–|—|vs\.?|v\.)\s+", re.IGNORECASE)
_INCOMPATIBLE_IDENTITY_STATUSES: frozenset[str] = frozenset({"conflict", "mismatch", "revoked"})
_UNVERIFIED_IDENTITY_STATUSES: frozenset[str] = frozenset({"unverified", "provisional", "unknown", ""})
_START_TIME_TOLERANCE_SEC: float = 900.0  # 15 minutes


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
        roi_frac = actual_roi_fraction(s1_c, f1, cp.stake_cents, f2)
        roi_dec = actual_roi_pct(s1_c, f1, cp.stake_cents, f2)
        if roi_frac is None or roi_dec is None:
            continue
        # Maximize worst_net_cents, then exact ROI, then minimize total stake, then minimize s1
        key = (cp.worst_net_cents, roi_frac, -(s1_c + cp.stake_cents), -s1_c)
        if best_key is None or key > best_key:
            best_key = key
            best_tuple = (s1_c, cp.stake_cents, cp.worst_net_cents, roi_dec)

    return best_tuple


# ---------------------------------------------------------------------------
# Strict Event / Team Identity & Settlement Compatibility Checks
# ---------------------------------------------------------------------------

def _norm_tokens(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode("ascii")
    raw_toks = [t for t in re.sub(r"[^a-z0-9]+", " ", plain).split() if len(t) >= 2]
    filtered = {t for t in raw_toks if t not in _CLUB_STOPWORDS}
    return filtered or set(raw_toks)


def _extract_leg_teams(leg: PilotLegInput) -> tuple[str, str] | None:
    if leg.home.strip() and leg.away.strip():
        return (leg.home.strip(), leg.away.strip())
    if leg.event_name.strip():
        parts = [p.strip() for p in _EVENT_SPLIT_RE.split(leg.event_name.strip()) if p.strip()]
        if len(parts) == 2:
            return (parts[0], parts[1])
    return None


def _teams_compatible_pair(
    left_a: str,
    left_b: str,
    right_a: str,
    right_b: str,
    *,
    sport: str,
    league_left: str = "",
    league_right: str = "",
) -> tuple[bool, str | None]:
    """Verify two (home, away) pairs do not contradict on team identity, squad class, or suffix."""
    kind = identity.participant_kind(left_a, left_b, sport)
    if kind != identity.participant_kind(right_a, right_b, sport):
        return (False, "identity_participant_kind_mismatch")

    def _pair_side_ok(name1: str, name2: str) -> tuple[bool, str | None]:
        cls1 = identity.squad_class_from_text(name1).fill(identity.squad_class_from_text(league_left))
        cls2 = identity.squad_class_from_text(name2).fill(identity.squad_class_from_text(league_right))
        if not identity.squad_strict_compatible(cls1, cls2, kind=kind):
            return (False, "identity_squad_class_mismatch")
        suf1 = identity.team_suffix_marker(name1)
        suf2 = identity.team_suffix_marker(name2)
        if suf1 != suf2:
            return (False, "identity_team_suffix_mismatch")
        tok1 = _norm_tokens(name1)
        tok2 = _norm_tokens(name2)
        if tok1 and tok2 and not (tok1 & tok2):
            return (False, "identity_team_mismatch")
        return (True, None)

    ok_s1, err_s1 = _pair_side_ok(left_a, right_a)
    ok_s2, err_s2 = _pair_side_ok(left_b, right_b)
    if ok_s1 and ok_s2:
        return (True, None)

    # Check swapped orientation (home/away reversed between FortunaSK and NikeSK)
    ok_sw1, err_sw1 = _pair_side_ok(left_a, right_b)
    ok_sw2, err_sw2 = _pair_side_ok(left_b, right_a)
    if ok_sw1 and ok_sw2:
        return (True, None)

    # Report the most specific mismatch reason
    for err in (err_s1, err_s2, err_sw1, err_sw2):
        if err and err != "identity_team_mismatch":
            return (False, err)
    return (False, "identity_team_mismatch")


def _check_known_incompatible_settlement(opp: PilotOpportunity, leg1: PilotLegInput, leg2: PilotLegInput) -> bool:
    """Return True iff ANY authoritative source classifies settlement as INCOMPATIBLE."""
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

    # Cross-check repository evidence table (D5)
    if opp.sport.strip() and opp.market.strip():
        try:
            fams = (
                arbitrage.book_family(PILOT_LEG1_BOOKMAKER),
                arbitrage.book_family(PILOT_LEG2_BOOKMAKER),
            )
            st, _ = settlement.settlement_status(opp.market.strip(), opp.sport.strip().lower(), fams)
            if st == settlement.INCOMPATIBLE:
                return True
        except Exception:
            pass

        # Cross-check R12+ settlement_tiers when full native leg proof fields are provided
        if leg1.type_id and leg2.type_id and leg1.semantics and leg2.semantics:
            try:
                tiers = eval_settlement_tiers(
                    opp.sport.strip().lower(),
                    opp.market.strip(),
                    [
                        {
                            "bookmaker": PILOT_LEG1_BOOKMAKER,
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
                            "bookmaker": PILOT_LEG2_BOOKMAKER,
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
                if tiers.get("completed") == settlement.INCOMPATIBLE:
                    return True
            except Exception:
                pass

    return False


class PilotGate:
    """Stateless deterministic pre-execution gate for R21 FortunaSK x NikeSK micro-pilot."""

    @staticmethod
    def evaluate(
        opportunity: PilotOpportunity,
        *,
        allow_unverified_pilot: bool,
        max_stake_eur: int,
        now_ts: float,
    ) -> PilotGateDecision:
        now = require_finite_ts(now_ts, "now_ts")
        if isinstance(max_stake_eur, bool) or not isinstance(max_stake_eur, int):
            raise TypeError("max_stake_eur must be a strict int")
        blocks: list[str] = []
        warnings: list[str] = []
        override_reasons: list[str] = []

        if len(opportunity.legs) != 2:
            return PilotGateDecision(
                allowed=False,
                blocks=("pilot_two_leg_only",),
                warnings=(),
                unverified_pilot_override=False,
                unverified_override_reasons=(),
            )

        # Canonicalize & strictly enforce ONLY FortunaSK x NikeSK
        canon_books: list[str] = []
        for lg in opportunity.legs:
            try:
                canon_books.append(canonical_bookmaker(lg.bookmaker))
            except Exception:
                canon_books.append("")
        if set(canon_books) != {PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER}:
            return PilotGateDecision(
                allowed=False,
                blocks=("pilot_pair_not_allowed",),
                warnings=(),
                unverified_pilot_override=False,
                unverified_override_reasons=(),
            )

        # Deterministic R16 storno-first ordering: MUST put FortunaSK as Leg 1, NikeSK as Leg 2
        try:
            ordered = select_leg_order(opportunity.legs, require_verified_leg1=True)
        except ValueError:
            return PilotGateDecision(
                allowed=False,
                blocks=("leg1_storno_unavailable",),
                warnings=(),
                unverified_pilot_override=False,
                unverified_override_reasons=(),
            )

        leg1: PilotLegInput = ordered[0].leg
        leg2: PilotLegInput = ordered[1].leg
        if ordered[0].canonical_bookmaker != PILOT_LEG1_BOOKMAKER or ordered[1].canonical_bookmaker != PILOT_LEG2_BOOKMAKER:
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
            if lg.confirmed_at is None:
                blocks.append(f"leg{idx}_missing_confirmed_at")
            elif isinstance(lg.confirmed_at, bool) or not isinstance(lg.confirmed_at, (int, float)) or not math.isfinite(float(lg.confirmed_at)):
                blocks.append(f"leg{idx}_invalid_confirmed_at")
            ev_start = lg.event_start_at if lg.event_start_at is not None else opportunity.event_start_at
            if ev_start is not None:
                if isinstance(ev_start, bool) or not isinstance(ev_start, (int, float)) or not math.isfinite(float(ev_start)):
                    blocks.append("invalid_event_start")
                elif now >= float(ev_start):
                    blocks.append("event_already_started")
            if isinstance(lg.price, float) or parse_price_fraction(lg.price) is None:
                blocks.append(f"leg{idx}_invalid_price")

        if leg1.outcome.strip() and leg2.outcome.strip() and leg1.outcome.strip().lower() == leg2.outcome.strip().lower():
            blocks.append("same_outcome_not_hedge")

        if not (leg1.storno_verified and leg1.storno_activated):
            blocks.append("leg1_storno_unavailable")

        # ------------------------------------------------------------------
        # HARD-BLOCK #1: Known INCOMPATIBLE settlement (NEVER overridable!)
        # ------------------------------------------------------------------
        if _check_known_incompatible_settlement(opportunity, leg1, leg2):
            blocks.append("settlement_incompatible")

        # ------------------------------------------------------------------
        # HARD-BLOCK #2: Identity conflict / mismatch / expiry (NEVER overridable!)
        # ------------------------------------------------------------------
        id_status = (opportunity.identity_status or "").strip().lower()
        if opportunity.identity_conflict:
            blocks.append("identity_conflict")
        if id_status in _INCOMPATIBLE_IDENTITY_STATUSES:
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

        teams1 = _extract_leg_teams(leg1)
        teams2 = _extract_leg_teams(leg2)
        if teams1 is not None and teams2 is not None:
            ok_teams, team_err = _teams_compatible_pair(
                teams1[0],
                teams1[1],
                teams2[0],
                teams2[1],
                sport=sport_norm or "soccer",
                league_left=leg1.league or opportunity.competition,
                league_right=leg2.league or opportunity.competition,
            )
            if not ok_teams and team_err:
                blocks.append(team_err)
        elif opportunity.home.strip() and opportunity.away.strip():
            # Validate any single leg that carries explicit team names against the opportunity event
            for lg_teams, lg_league in ((teams1, leg1.league), (teams2, leg2.league)):
                if lg_teams is not None:
                    ok_t, t_err = _teams_compatible_pair(
                        opportunity.home.strip(),
                        opportunity.away.strip(),
                        lg_teams[0],
                        lg_teams[1],
                        sport=sport_norm or "soccer",
                        league_left=opportunity.competition,
                        league_right=lg_league or opportunity.competition,
                    )
                    if not ok_t and t_err:
                        blocks.append(t_err)

        # ------------------------------------------------------------------
        # Unverified settlement/identity pilot override evaluation
        # (only when NOT incompatible/mismatched/expired; conflicting tiers fail closed)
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
            bool(completed_signals)
            and all(sig == settlement.VERIFIED for sig in completed_signals)
            and (ss_norm in (None, "verified", "compatible"))
        )
        identity_valid_until_ok = (
            opportunity.identity_valid_until is None
            or (
                not isinstance(opportunity.identity_valid_until, bool)
                and isinstance(opportunity.identity_valid_until, (int, float))
                and math.isfinite(float(opportunity.identity_valid_until))
                and float(opportunity.identity_valid_until) > now
            )
        )
        identity_verified_clean = (
            opportunity.identity_verified is True
            and not opportunity.identity_conflict
            and id_status in ("verified", "")
            and identity_valid_until_ok
        )

        if not settlement_verified and "settlement_incompatible" not in blocks:
            override_reasons.append("settlement_unverified")
        if not identity_verified_clean and not any(
            b in blocks for b in ("identity_conflict", "identity_mismatch", "identity_expired")
        ):
            override_reasons.append("identity_unverified")

        unverified_override = False
        if override_reasons:
            if allow_unverified_pilot:
                unverified_override = True
                warnings.append("unverified_pilot_override_active")
            else:
                blocks.extend(override_reasons)

        # ------------------------------------------------------------------
        # WholeEuroAlloc optimal sizing within <= max_stake_eur (hard <= 15 EUR)
        # ------------------------------------------------------------------
        s1_c = s2_c = 0
        w_cents: int | None = None
        roi_dec: Decimal | None = None
        if not any(b.endswith("_invalid_price") for b in blocks):
            solved = solve_whole_euro_pilot_stakes(
                leg1.price,
                leg2.price,
                max_stake_eur=min(int(max_stake_eur), PILOT_HARD_MAX_STAKE_EUR),
            )
            if solved is None:
                blocks.append("no_profitable_whole_euro_allocation")
            else:
                s1_c, s2_c, w_cents, roi_dec = solved

        uniq_blocks = tuple(dict.fromkeys(blocks))
        return PilotGateDecision(
            allowed=len(uniq_blocks) == 0,
            blocks=uniq_blocks,
            warnings=tuple(dict.fromkeys(warnings)),
            unverified_pilot_override=unverified_override,
            unverified_override_reasons=tuple(dict.fromkeys(override_reasons)),
            leg1=leg1,
            leg2=leg2,
            leg1_stake_cents=s1_c,
            leg2_stake_cents=s2_c,
            worst_net_cents=w_cents,
            actual_roi_pct=roi_dec,
        )


# ---------------------------------------------------------------------------
# Helpers for BetTracker v2 & Telegram Bridge Calls
# ---------------------------------------------------------------------------

def _sec_to_us(ts: float, *, max_ts: float | None = None) -> int:
    eff = float(ts) if max_ts is None else min(float(ts), float(max_ts))
    return max(1, int(math.floor(eff * 1_000_000)))


def _remaining_storno_sec(
    accepted_at: float | None,
    now_ts: float,
    *,
    event_start_at: float | None = None,
    ticket_deadline_at: float | None = None,
) -> float | None:
    if accepted_at is None:
        return None
    sw = evaluate_storno_window(
        PILOT_LEG1_BOOKMAKER,
        accepted_at,
        now_ts,
        event_start_at=event_start_at,
        ticket_deadline_at=ticket_deadline_at,
    )
    return sw.remaining_sec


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

        self.ledger_bridge = ledger_bridge if ledger_bridge is not None else NullPilotLedgerBridge()
        self.telegram = telegram_notifier if telegram_notifier is not None else NullPilotTelegramNotifier()

        if recover_on_init:
            self.recover_on_startup()

    def _now(self, now_ts: float | None = None) -> float:
        return require_finite_ts(self._clock() if now_ts is None else now_ts, "now_ts")

    def recover_on_startup(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Recover any crashed in-flight journal executions & PilotStore attempts fail-closed."""
        now = self._now(now_ts)
        journal_recs = recover_all_inflight(self.journal, now_ts=now)
        store_recs = self.store.recover_crashed_in_flight(now_ts=now)
        halted_any = any(r.get("halted") for r in store_recs)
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
        return self.store.build_status(now_ts=now, env=self._env, recent_audit_count=audit_cnt)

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
        return self.store.update_config(
            patch,
            authorize=authorize,
            now_ts=now,
            env=self._env,
            recent_audit_count=audit_cnt,
        )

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
        audit_cnt = self.audit_store.count_attempts()
        status = self.store.latch_halt(
            code=PilotAnomalyCode.OPERATOR_EMERGENCY_STOP,
            reason=clean_reason,
            preserve_existing_if_more_severe=True,
            authorize=authorize,
            now_ts=now,
            env=self._env,
            recent_audit_count=audit_cnt,
        )
        self._safe_notify(
            "notify_anomaly_stop",
            PilotAnomalyCode.OPERATOR_EMERGENCY_STOP.value,
            clean_reason,
        )
        return status

    def force_pilot_off(self, reason: str, *, now_ts: float | None = None) -> None:
        """Force live_enabled=False and dry_run=False (e.g. on login-start or logout)."""
        self.store.force_pilot_off(reason, now_ts=self._now(now_ts))

    def update_session_state(
        self,
        bookmaker: str,
        session_snapshot: SessionHealthResult | Mapping[str, Any],
        *,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Persist session snapshot; if live mode was armed and session dropped, latch HALT + alert."""
        now = self._now(now_ts)
        sess, halted = self.store.update_session_state(bookmaker, session_snapshot, now_ts=now)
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

    def _safe_notify(self, method: str, *args: Any, **kwargs: Any) -> None:
        fn = getattr(self.telegram, method, None)
        if not callable(fn):
            return
        try:
            fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            log.warning("Pilot Telegram %s failed: %s", method, type(exc).__name__)

    def _safe_ledger(self, method: str, payload: Any) -> Any:
        fn = getattr(self.ledger_bridge, method, None)
        if not callable(fn):
            return None
        try:
            return fn(payload)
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
        match: str | None = None,
        remaining_storno_sec: float | None = None,
        notify_kind: str = "anomaly",  # "anomaly" | "storno_failed"
        storno_status: str = "FAILED",
        stake_cents: int | None = None,
    ) -> None:
        if bookmaker in PILOT_BOOKMAKERS and code in (
            PilotAnomalyCode.LOGGED_OUT,
            PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA,
            PilotAnomalyCode.ACCESS_DENIED_WAF,
        ):
            is_att = code != PilotAnomalyCode.LOGGED_OUT
            try:
                self.store.update_session_state(
                    bookmaker,
                    SessionHealthResult(
                        bookmaker=bookmaker,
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
        self.store.latch_halt(
            code=code,
            reason=reason,
            attempt_id=attempt_id,
            now_ts=now_ts,
            env=self._env,
        )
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
            self._safe_notify(
                "notify_anomaly_stop",
                code.value.upper(),
                reason,
                bookmaker=bookmaker,
                ticket_id=ticket_id,
                match=match,
                audit_attempt_id=attempt_id,
                remaining_storno_minutes=rem_min,
            )

    def _preflight_live_sessions(self, now: float) -> tuple[bool, PilotAnomalyCode, str | None, str]:
        """Actively run read-only ``check_session_health()`` on BOTH FortunaSK & NikeSK before Leg 1 submit."""
        for bm in PILOT_BOOKMAKERS:
            adapter = self.adapters.get(bm)
            if adapter is None:
                return (False, PilotAnomalyCode.UNHANDLED_EXCEPTION, bm, f"Missing adapter for {bm}")
            try:
                health = adapter.check_session_health()
            except PilotAdapterAnomalyError as exc:
                self._persist_dropped_session(bm, exc.anomaly_code, exc.detail, now)
                return (False, exc.anomaly_code, bm, exc.detail)
            except Exception as exc:
                return (False, PilotAnomalyCode.UNHANDLED_EXCEPTION, bm, f"{bm} check_session_health error: {type(exc).__name__}")
            # Stamp authoritative probe timestamp so live preflight freshness is accurate
            fresh_health = SessionHealthResult(
                bookmaker=health.bookmaker,
                status=health.status,
                logged_in=health.logged_in,
                checked_at=now,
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
                detail=health.detail,
            )
            self.store.update_session_state(bm, fresh_health, now_ts=now)
            if not fresh_health.logged_in or fresh_health.status != PilotSessionStatus.LOGGED_IN:
                anom = (
                    fresh_health.anomaly_code
                    if fresh_health.anomaly_code != PilotAnomalyCode.NONE
                    else (
                        PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA
                        if fresh_health.needs_attention
                        else PilotAnomalyCode.LOGGED_OUT
                    )
                )
                return (False, anom, bm, f"{bm} session unhealthy: {fresh_health.detail or fresh_health.status.value}")
        return (True, PilotAnomalyCode.NONE, None, "")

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
    ) -> PilotAttemptResult:
        """Evaluate and execute one candidate opportunity in current pilot mode (DRY_RUN or LIVE)."""
        now = self._now(now_ts)
        match_name = opportunity.resolved_match_name()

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
            hard_blockers = tuple(b for b in status_snap["enable_live_blockers"] if not b.endswith("_stale"))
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

        # Require both FortunaSK & NikeSK adapters registered
        fortuna = self.adapters.get(PILOT_LEG1_BOOKMAKER)
        nike = self.adapters.get(PILOT_LEG2_BOOKMAKER)
        if fortuna is None or nike is None:
            return PilotAttemptResult(
                attempt_id="",
                execution_id="",
                mode=run_mode,
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=("adapters_not_configured",),
                reason="Both FortunaSK and NikeSK adapters are required",
            )

        # 2. Pre-execution PilotGate (allowed pair, incompatible/identity hard-blocks, WholeEuroAlloc <= max_stake_eur <= 15)
        cfg = self.store.get_config()
        eff_max_stake_eur = min(cfg.max_stake_eur, PILOT_HARD_MAX_STAKE_EUR)
        gate = PilotGate.evaluate(
            opportunity,
            allow_unverified_pilot=cfg.allow_unverified_pilot,
            max_stake_eur=eff_max_stake_eur,
            now_ts=now,
        )
        if not gate.allowed:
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
                reason=",".join(gate.blocks),
            )

        assert gate.leg1 is not None and gate.leg2 is not None
        leg1_in = gate.leg1
        leg2_in = gate.leg2

        # 3. Live preflight session health check before reserving slot
        if not is_dry_run and self.check_session_before_live:
            ok_sess, sess_anom, sess_bm, sess_msg = self._preflight_live_sessions(now)
            if not ok_sess:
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
                )

        # 4. Atomically reserve attempt + DST-safe 3/day cap BEFORE creating audit dir (no orphan dirs on reject)
        attempt_id = generate_attempt_id(now)
        execution_id = f"pilot-{attempt_id}"
        planned_audit_dir = str(self.audit_store.audit_root / attempt_id)
        try:
            self.store.reserve_attempt(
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
            )
        except (PilotConflictError, PilotPreconditionError) as exc:
            return PilotAttemptResult(
                attempt_id=attempt_id,
                execution_id=execution_id,
                mode=run_mode,
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=(exc.code,),
                reason=exc.detail or exc.code,
                audit_dir=None,
            )
        try:
            audit = self.audit_store.start_attempt(attempt_id=attempt_id, started_at=now)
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
            self._trigger_halt(
                code=PilotAnomalyCode.UNHANDLED_EXCEPTION,
                reason=f"Audit store init failed: {type(exc).__name__}",
                now_ts=now,
                attempt_id=attempt_id,
                match=match_name,
            )
            raise

        # Runtime tracking for attempt.json summary & exception recovery
        cmd_seq = 0

        def next_cmd(tag: str) -> str:
            nonlocal cmd_seq
            cmd_seq += 1
            return f"{execution_id}:c{cmd_seq:04d}:{tag}"

        clock_now = now
        sm: ExecutionStateMachine | None = None
        planned_s1: int = gate.leg1_stake_cents
        planned_s2: int = gate.leg2_stake_cents
        s2_sub: int = gate.leg2_stake_cents
        leg1_submit_dispatched: bool = False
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
        ) -> None:
            l1_stake_c = l1_acc_c if l1_acc_c is not None else gate.leg1_stake_cents
            l2_stake_c = l2_acc_c if l2_acc_c is not None else gate.leg2_stake_cents
            tot_c = (l1_stake_c or 0) + (l2_stake_c or 0)
            net_eur_str = format_eur_exact(guar_net_c)[0] if guar_net_c is not None else None
            roi_val: float | None = None
            if l1_acc_c and l2_acc_c and l1_acc_o and l2_acc_o:
                r = actual_roi_pct(l1_acc_c, l1_acc_o, l2_acc_c, l2_acc_o)
                roi_val = float(r) if r is not None else None
            elif gate.actual_roi_pct is not None:
                roi_val = float(gate.actual_roi_pct)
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
                "total_stake_eur": tot_c // 100 if tot_c % 100 == 0 else format_eur_exact(tot_c)[0],
                "total_stake_cents": tot_c,
                "guaranteed_net_profit_eur": net_eur_str,
                "guaranteed_net_profit_cents": guar_net_c,
                "leg1": {
                    "bookmaker": PILOT_LEG1_BOOKMAKER,
                    "selection": leg1_in.selection_name or leg1_in.outcome,
                    "expected_odds": str(coerce_exact_odds(leg1_in.price, "leg1.price")),
                    "observed_odds": str(l1_acc_o or leg1_obs_odds) if (l1_acc_o or leg1_obs_odds) else None,
                    "stake_eur": l1_stake_c // 100 if l1_stake_c % 100 == 0 else format_eur_exact(l1_stake_c)[0],
                    "stake_cents": l1_stake_c,
                    "ticket_id": l1_tid,
                    "outcome": leg1_outcome_label,
                },
                "leg2": {
                    "bookmaker": PILOT_LEG2_BOOKMAKER,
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
                "error_code": None if anomaly_val == PilotAnomalyCode.NONE else anomaly_val.value,
                "error_message": reason_val if status_val in (PilotAttemptStatus.FAILED, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, PilotAttemptStatus.ABORTED) else None,
            }
            audit.write_summary(summary)
            self.audit_store.enforce_retention(protect_attempt_ids={attempt_id})

        try:
            # 5. Plan in 16-state ExecutionStateMachine (with hard <= max_stake_eur <= 15 EUR cap)
            max_stake_cents = eff_max_stake_eur * 100
            exec_policy = ExecutionPolicy(
                daily_ticket_limit=None,  # PilotStore enforces DST-safe 3/day cap atomically
                daily_turnover_cap_cents=0,
                per_arb_cap_cents=max_stake_cents,
                per_leg_cap_cents=max_stake_cents,
                active_hours_start=None,
                active_hours_end=None,
                spacing_sec=0,
                two_leg_only=True,
                require_verified_completed_settlement=not gate.unverified_pilot_override,
                require_verified_postponement_settlement=False,
                require_online_cancellable_leg1=True,
                block_jurisdiction_blocked=True,
                enforce_storno_window_before_leg2=True,
            )

            ev_start_l1 = leg1_in.event_start_at if leg1_in.event_start_at is not None else opportunity.event_start_at
            ev_start_l2 = leg2_in.event_start_at if leg2_in.event_start_at is not None else opportunity.event_start_at
            q1 = LegQuote(
                bookmaker=PILOT_LEG1_BOOKMAKER,
                price=coerce_exact_odds(leg1_in.price, "leg1.price"),
                outcome=leg1_in.outcome,
                fixture=leg1_in.fixture,
                market_id=leg1_in.market_id,
                selection_id=leg1_in.selection_id,
                confirmed_at=leg1_in.confirmed_at,
                status=leg1_in.status,
                currency="EUR",
                semantics=leg1_in.semantics,
                event_start_at=ev_start_l1,
                is_live=False,
                storno_verified=True,
                storno_activated=leg1_in.storno_activated,
                ticket_storno_deadline_at=leg1_in.ticket_storno_deadline_at,
            )
            q2 = LegQuote(
                bookmaker=PILOT_LEG2_BOOKMAKER,
                price=coerce_exact_odds(leg2_in.price, "leg2.price"),
                outcome=leg2_in.outcome,
                fixture=leg2_in.fixture,
                market_id=leg2_in.market_id,
                selection_id=leg2_in.selection_id,
                confirmed_at=leg2_in.confirmed_at,
                status=leg2_in.status,
                currency="EUR",
                semantics=leg2_in.semantics,
                event_start_at=ev_start_l2,
                is_live=False,
                storno_verified=True,
                storno_activated=leg2_in.storno_activated,
                ticket_storno_deadline_at=leg2_in.ticket_storno_deadline_at,
            )

            ev_meta = EventIdentity(
                event_id=opportunity.opportunity_id,
                canonical_id=opportunity.opportunity_id,
                sport=opportunity.sport,
                home=opportunity.home,
                away=opportunity.away,
                start=opportunity.event_start_at,
                legs=(
                    {"bookmaker": PILOT_LEG1_BOOKMAKER, "fixture": leg1_in.fixture},
                    {"bookmaker": PILOT_LEG2_BOOKMAKER, "fixture": leg2_in.fixture},
                ),
            )
            raw_sett_completed = opportunity.settlement_completed or opportunity.settlement or "unverified"
            sm = ExecutionStateMachine.plan(
                self.journal,
                next_cmd("plan"),
                execution_id,
                legs=(q1, q2),
                policy=exec_policy,
                now_ts=clock_now,
                anchor_euros=gate.leg1_stake_cents // 100,
                event=ev_meta,
                detected_at=opportunity.detected_at,
                settlement_completed=raw_sett_completed,
                settlement_status=opportunity.settlement_status,
                # Policy enforces identity_verified=True; PilotGate already hard-blocked all mismatches/conflicts/expiry
                # and recorded the honest raw status in PilotStore, attempt.json, BetTracker v2, and Telegram.
                identity_verified=True if gate.unverified_pilot_override else bool(opportunity.identity_verified),
                is_live=False,
            )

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
                    "raw_identity_verified": opportunity.identity_verified,
                    "raw_identity_status": opportunity.identity_status,
                    "raw_settlement": raw_sett_completed,
                },
                ts=clock_now,
            )

            # ------------------------------------------------------------------
            # STEP 1: Prepare Leg 1 (FortunaSK) — Live Odds & Cap Re-Verification
            # ------------------------------------------------------------------
            planned_s1 = int(sm.runtime["planned_leg1_cents"])
            planned_s2 = int(sm.runtime["planned_leg2_cents"])
            exp_odds1 = coerce_exact_odds(q1.price, "q1.price")
            exp_odds2 = coerce_exact_odds(q2.price, "q2.price")

            prep1: PilotPrepareResult = fortuna.prepare_leg(
                PilotPrepareRequest(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    command_id=next_cmd("prep_leg1"),
                    leg_role=LegRole.LEG1,
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    stake_cents=planned_s1,
                    expected_odds=exp_odds1,
                    min_acceptable_odds=exp_odds1,
                    requested_at=clock_now,
                    match_url=leg1_in.match_url,
                    match_name=match_name,
                    market=opportunity.market,
                    selection=leg1_in.selection_name or leg1_in.outcome,
                    outcome=leg1_in.outcome,
                    fixture=leg1_in.fixture,
                    market_id=leg1_in.market_id,
                    selection_id=leg1_in.selection_id,
                    event_start_at=ev_start_l1,
                ),
                audit=audit,
            )
            clock_now = max(clock_now, prep1.observed_at)
            leg1_obs_odds = prep1.live_odds
            if prep1.storno_available is not None:
                leg1_storno_activated = prep1.storno_available
            if prep1.ticket_storno_deadline_at is not None:
                leg1_ticket_deadline_at = prep1.ticket_storno_deadline_at

            if prep1.anomaly_code in CRITICAL_HALT_ANOMALIES:
                final_anomaly = prep1.anomaly_code
                final_status = PilotAttemptStatus.FAILED
                final_reason = prep1.reason or f"leg1_prepare_anomaly:{prep1.anomaly_code.value}"
                leg1_outcome_label = prep1.anomaly_code.value.upper()
                sm.abort(next_cmd("abort_leg1_anomaly"), clock_now, reason=final_reason)
                halt_triggered = True
                self._trigger_halt(
                    code=prep1.anomaly_code,
                    reason=final_reason,
                    now_ts=clock_now,
                    attempt_id=attempt_id,
                    bookmaker=PILOT_LEG1_BOOKMAKER,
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
                    leg1_ticket_id=leg1_ticket_id,
                    leg2_ticket_id=leg2_ticket_id,
                    leg1_acc_cents=leg1_acc_cents,
                    leg2_acc_cents=leg2_acc_cents,
                    leg1_acc_odds=leg1_acc_odds,
                    leg2_acc_odds=leg2_acc_odds,
                    guaranteed_net_cents=guaranteed_net_cents,
                    storno_triggered=storno_triggered,
                    storno_confirmed=storno_confirmed,
                    anomaly=final_anomaly,
                    halt_triggered=halt_triggered,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            if prep1.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN) or prep1.live_odds is None:
                final_reason = prep1.reason or f"leg1_prepare_{prep1.status.value.lower()}"
                leg1_outcome_label = prep1.status.value
                sm.abort(next_cmd("abort_prep_leg1"), clock_now, reason=final_reason)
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

            if prep1.storno_available is False:
                final_reason = "leg1_storno_not_activated_on_betslip"
                leg1_outcome_label = "STORNO_UNAVAILABLE"
                sm.abort(next_cmd("abort_leg1_no_storno"), clock_now, reason=final_reason)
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

            eff_l1_odds = prep1.live_odds
            # Re-verify profitability with live FortunaSK odds & any prepare stake cap
            w_after_prep1 = worst_net_cents(planned_s1, eff_l1_odds, planned_s2, exp_odds2)
            if prep1.max_stake_cents is not None and prep1.max_stake_cents < planned_s1:
                final_reason = f"leg1_prepare_capped_below_planned:{prep1.max_stake_cents}<{planned_s1}"
                leg1_outcome_label = "CAPPED_ABORT"
                sm.abort(next_cmd("abort_leg1_prep_cap"), clock_now, reason=final_reason)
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
                    guaranteed_net_cents=w_after_prep1,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )
            if w_after_prep1 is None or w_after_prep1 <= 0:
                final_reason = "leg1_live_odds_shift_non_positive"
                leg1_outcome_label = "ODDS_SHIFTED_ABORT"
                sm.abort(next_cmd("abort_leg1_odds"), clock_now, reason=final_reason)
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
                    guaranteed_net_cents=w_after_prep1,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            # ------------------------------------------------------------------
            # DRY-RUN BRANCH (stop_before_submit=True — ZERO submit clicks!)
            # ------------------------------------------------------------------
            if is_dry_run:
                sub1_dry = fortuna.submit_leg(
                    PilotSubmitRequest(
                        attempt_id=attempt_id,
                        execution_id=execution_id,
                        intent_id=f"{execution_id}:DRY_LEG1",
                        command_id=next_cmd("dry_submit_leg1"),
                        leg_role=LegRole.LEG1,
                        bookmaker=PILOT_LEG1_BOOKMAKER,
                        stake_cents=planned_s1,
                        expected_odds=eff_l1_odds,
                        min_acceptable_odds=eff_l1_odds,
                        submitted_at=clock_now,
                        prepare_token=prep1.prepare_token,
                        armed_token=None,
                        match_url=leg1_in.match_url,
                        match_name=match_name,
                        market=opportunity.market,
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
                        bookmaker=PILOT_LEG1_BOOKMAKER,
                        ticket_id=sub1_dry.ticket_id,
                        match=match_name,
                    )
                else:
                    prep2_dry = nike.prepare_leg(
                        PilotPrepareRequest(
                            attempt_id=attempt_id,
                            execution_id=execution_id,
                            command_id=next_cmd("dry_prep_leg2"),
                            leg_role=LegRole.LEG2,
                            bookmaker=PILOT_LEG2_BOOKMAKER,
                            stake_cents=planned_s2,
                            expected_odds=exp_odds2,
                            min_acceptable_odds=exp_odds2,
                            requested_at=clock_now,
                            match_url=leg2_in.match_url,
                            match_name=match_name,
                            market=opportunity.market,
                            selection=leg2_in.selection_name or leg2_in.outcome,
                            outcome=leg2_in.outcome,
                            fixture=leg2_in.fixture,
                            market_id=leg2_in.market_id,
                            selection_id=leg2_in.selection_id,
                            event_start_at=ev_start_l2,
                        ),
                        audit=audit,
                    )
                    clock_now = max(clock_now, prep2_dry.observed_at)
                    leg2_obs_odds = prep2_dry.live_odds
                    if prep2_dry.anomaly_code in CRITICAL_HALT_ANOMALIES:
                        final_anomaly = prep2_dry.anomaly_code
                        final_status = PilotAttemptStatus.FAILED
                        final_reason = prep2_dry.reason or prep2_dry.anomaly_code.value
                        leg2_outcome_label = prep2_dry.anomaly_code.value.upper()
                        sm.abort(next_cmd("abort_dry_leg2_anomaly"), clock_now, reason=final_reason)
                        halt_triggered = True
                        self._trigger_halt(
                            code=prep2_dry.anomaly_code,
                            reason=final_reason,
                            now_ts=clock_now,
                            attempt_id=attempt_id,
                            bookmaker=PILOT_LEG2_BOOKMAKER,
                            match=match_name,
                        )
                    elif prep2_dry.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN):
                        leg2_outcome_label = prep2_dry.status.value
                        final_status = PilotAttemptStatus.ABORTED
                        final_reason = prep2_dry.reason or f"dry_run_leg2_prepare_{prep2_dry.status.value.lower()}"
                        sm.abort(next_cmd("abort_dry_leg2_prep"), clock_now, reason=final_reason)
                    else:
                        sub2_dry = nike.submit_leg(
                            PilotSubmitRequest(
                                attempt_id=attempt_id,
                                execution_id=execution_id,
                                intent_id=f"{execution_id}:DRY_LEG2",
                                command_id=next_cmd("dry_submit_leg2"),
                                leg_role=LegRole.LEG2,
                                bookmaker=PILOT_LEG2_BOOKMAKER,
                                stake_cents=planned_s2,
                                expected_odds=prep2_dry.live_odds or exp_odds2,
                                min_acceptable_odds=prep2_dry.live_odds or exp_odds2,
                                submitted_at=clock_now,
                                prepare_token=prep2_dry.prepare_token,
                                armed_token=None,
                                match_url=leg2_in.match_url,
                                match_name=match_name,
                                market=opportunity.market,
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
                                bookmaker=PILOT_LEG2_BOOKMAKER,
                                ticket_id=sub2_dry.ticket_id,
                                match=match_name,
                            )
                        else:
                            final_status = PilotAttemptStatus.DRY_RUN_COMPLETE
                            final_reason = "dry_run_stop_before_submit"
                            sm.abort(next_cmd("abort_dry_run_complete"), clock_now, reason=final_reason)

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
                    guaranteed_net_cents=w_after_prep1,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=final_anomaly,
                    halt_triggered=halt_triggered,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            # ------------------------------------------------------------------
            # STEP 2: LIVE Pre-Submit Safety Re-Check + Intent + Single Submit Leg 1 (FortunaSK)
            # ------------------------------------------------------------------
            ks_now, ks_now_reason = self.kill_switch.is_engaged(env=self._env)
            env_live_now = is_pilot_env_live_allowed(self._env)
            cfg_now = self.store.get_config()
            if ks_now or not env_live_now or cfg_now.halted or not cfg_now.live_enabled:
                pre_abort_reasons: list[str] = []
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

            out_b1 = sm.begin_leg1_submit(
                next_cmd("begin_leg1"),
                clock_now,
                detected_at=opportunity.detected_at,
                kill_switch_active=ks_now,
                review_approved=True,
            )
            if not out_b1.external_submit_allowed:
                final_reason = str(out_b1.details.get("blocks") or "pre_submit_blocked")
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
            leg1_submit_dispatched = True
            intent1_id = str(out_b1.details.get("intent_id") or f"{execution_id}:LEG1")
            armed1 = f"armed:{attempt_id}:LEG1:{secrets.token_hex(8)}"
            sub1: PilotSubmitResult = fortuna.submit_leg(
                PilotSubmitRequest(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    intent_id=intent1_id,
                    command_id=next_cmd("submit_leg1"),
                    leg_role=LegRole.LEG1,
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    stake_cents=planned_s1,
                    expected_odds=eff_l1_odds,
                    min_acceptable_odds=eff_l1_odds,
                    submitted_at=leg1_submitted_at,
                    prepare_token=prep1.prepare_token,
                    armed_token=armed1,
                    match_url=leg1_in.match_url,
                    match_name=match_name,
                    market=opportunity.market,
                    selection=leg1_in.selection_name or leg1_in.outcome,
                    outcome=leg1_in.outcome,
                    fixture=leg1_in.fixture,
                    market_id=leg1_in.market_id,
                    selection_id=leg1_in.selection_id,
                ),
                dry_run=False,
                audit=audit,
            )
            clock_now = max(clock_now, sub1.observed_at)
            if sub1.storno_activated is not None:
                leg1_storno_activated = sub1.storno_activated
            if sub1.ticket_storno_deadline_at is not None:
                leg1_ticket_deadline_at = sub1.ticket_storno_deadline_at

            if sub1.status == PilotSubmitStatus.REJECTED:
                leg1_outcome_label = "REJECTED"
                final_reason = sub1.reason or "leg1_rejected"
                sm.reject_leg1(next_cmd("reject_leg1"), clock_now, reason=final_reason, auto_abort=True)
                if sub1.anomaly_code in CRITICAL_HALT_ANOMALIES:
                    halt_triggered = True
                    final_anomaly = sub1.anomaly_code
                    self._trigger_halt(
                        code=sub1.anomaly_code,
                        reason=final_reason,
                        now_ts=clock_now,
                        attempt_id=attempt_id,
                        bookmaker=PILOT_LEG1_BOOKMAKER,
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
                sm.mark_leg1_uncertain(next_cmd("uncertain_leg1"), clock_now, reason=final_reason)
                sm.reconcile_leg1(next_cmd("escalate_leg1_unc"), clock_now, outcome="manual", reason=final_reason)
                self._safe_ledger(
                    "record_submit_uncertain",
                    {
                        "audit_attempt_id": attempt_id,
                        "bookmaker": PILOT_LEG1_BOOKMAKER,
                        "phase": "LEG1",
                        "stake_cents": planned_s1,
                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                        "submitted_us": _sec_to_us(leg1_submitted_at, max_ts=self._now()),
                        "reason": final_reason,
                        "sport": opportunity.sport or "other",
                        "home": opportunity.home or leg1_in.home or "Home",
                        "away": opportunity.away or leg1_in.away or "Away",
                        "canonical_market": opportunity.market or "unknown",
                        "outcome": leg1_in.outcome,
                        "description": leg1_in.selection_name or leg1_in.outcome,
                        "unverified_pilot_override": gate.unverified_pilot_override,
                        "fixture": leg1_in.fixture,
                        "market_id": leg1_in.market_id,
                        "selection_id": leg1_in.selection_id,
                        "observed_ticket_id": sub1.ticket_id,
                    },
                )
                halt_triggered = True
                self._trigger_halt(
                    code=final_anomaly,
                    reason=final_reason,
                    now_ts=clock_now,
                    attempt_id=attempt_id,
                    bookmaker=PILOT_LEG1_BOOKMAKER,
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
            # Guard against slight bookmaker clock skew behind local submitted_at
            leg1_acc_at = max(float(sub1.accepted_at), float(leg1_submitted_at))
            clock_now = max(clock_now, leg1_acc_at)

            # Handle anomalous fill > planned_s1 explicitly: record real ticket spend FIRST, then halt!
            if leg1_acc_cents > planned_s1 or leg1_acc_cents > max_stake_cents:
                leg1_outcome_label = "OVER_PLANNED_ANOMALY"
                final_anomaly = PilotAnomalyCode.UNCERTAIN
                final_reason = f"leg1_accepted_exceeds_planned:{leg1_acc_cents}>{planned_s1}"
                sm.mark_leg1_uncertain(next_cmd("unc_leg1_over"), clock_now, reason=final_reason)
                sm.reconcile_leg1(next_cmd("man_leg1_over"), clock_now, outcome="manual", reason=final_reason)
                bt1_over = self._safe_ledger(
                    "record_leg1_placed",
                    _build_leg_fill_payload(
                        attempt_id=attempt_id,
                        bookmaker=PILOT_LEG1_BOOKMAKER,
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
                    leg1_acc_at,
                    clock_now,
                    event_start_at=ev_start_l1,
                    ticket_deadline_at=leg1_ticket_deadline_at,
                )
                if leg1_bt_op_id and leg1_bt_ticket_id:
                    self._safe_ledger(
                        "record_needs_manual",
                        {
                            "audit_attempt_id": attempt_id,
                            "leg1_op_id": leg1_bt_op_id,
                            "leg1_bt_ticket_id": leg1_bt_ticket_id,
                            "leg1_ticket_id": leg1_ticket_id,
                            "bookmaker": PILOT_LEG1_BOOKMAKER,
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
                    bookmaker=PILOT_LEG1_BOOKMAKER,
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
            leg1_outcome_label = "CAPPED" if is_leg1_capped else "ACCEPTED"

            if is_leg1_capped:
                sm.cap_leg1(
                    next_cmd("cap_leg1"),
                    clock_now,
                    ticket_id=leg1_ticket_id,
                    accepted_cents=leg1_acc_cents,
                    accepted_odds=leg1_acc_odds,
                    accepted_at=leg1_acc_at,
                )
            else:
                sm.confirm_leg1(
                    next_cmd("confirm_leg1"),
                    clock_now,
                    ticket_id=leg1_ticket_id,
                    accepted_cents=leg1_acc_cents,
                    accepted_odds=leg1_acc_odds,
                    accepted_at=leg1_acc_at,
                )

            # Real-time BetTracker v2 recording + Alert #1 IMMEDIATELY after Leg 1 fill!
            bt1 = self._safe_ledger(
                "record_leg1_placed",
                _build_leg_fill_payload(
                    attempt_id=attempt_id,
                    bookmaker=PILOT_LEG1_BOOKMAKER,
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
                    capped=is_leg1_capped,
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
                bookmaker=PILOT_LEG1_BOOKMAKER,
                unverified_pilot_override=gate.unverified_pilot_override,
                audit_attempt_id=attempt_id,
                capped=is_leg1_capped,
            )

            # ------------------------------------------------------------------
            # STEP 3: Prepare Leg 2 (NikeSK) & Exact Fixed-Cent LEG2_RECALC
            # ------------------------------------------------------------------
            # Track whether a critical NikeSK anomaly occurred (still try Fortuna storno first, THEN halt!)
            deferred_halt_anomaly: PilotAnomalyCode = PilotAnomalyCode.NONE
            deferred_halt_reason: str = ""
            deferred_halt_bm: str | None = None

            leg2_cap = CapSpec(
                leg_cap_euros=eff_max_stake_eur - 1,
                total_cap_cents=max_stake_cents,
                total_cap_euros=eff_max_stake_eur,
            )
            _, est_s2 = fit_fixed(0, leg1_acc_cents, (leg1_acc_odds, exp_odds2), leg2_cap)
            req_s2 = est_s2 if est_s2 >= 100 else max(100, min(planned_s2, max_stake_cents - leg1_acc_cents))
            req_s2 = (req_s2 // 100) * 100
            if req_s2 < 100:
                leg2_outcome_label = "NO_WHOLE_EURO_FIT"
                sm.fail_leg2_prepare(next_cmd("fail_leg2_no_fit"), clock_now, reason="leg2_no_whole_euro_fit")
            else:
                try:
                    prep2: PilotPrepareResult = nike.prepare_leg(
                        PilotPrepareRequest(
                            attempt_id=attempt_id,
                            execution_id=execution_id,
                            command_id=next_cmd("prep_leg2"),
                            leg_role=LegRole.LEG2,
                            bookmaker=PILOT_LEG2_BOOKMAKER,
                            stake_cents=req_s2,
                            expected_odds=exp_odds2,
                            min_acceptable_odds=exp_odds2,
                            requested_at=clock_now,
                            match_url=leg2_in.match_url,
                            match_name=match_name,
                            market=opportunity.market,
                            selection=leg2_in.selection_name or leg2_in.outcome,
                            outcome=leg2_in.outcome,
                            fixture=leg2_in.fixture,
                            market_id=leg2_in.market_id,
                            selection_id=leg2_in.selection_id,
                            event_start_at=ev_start_l2,
                        ),
                        audit=audit,
                    )
                except PilotAdapterAnomalyError as exc:
                    deferred_halt_anomaly = exc.anomaly_code
                    deferred_halt_reason = exc.detail
                    deferred_halt_bm = PILOT_LEG2_BOOKMAKER
                    leg2_outcome_label = exc.anomaly_code.value.upper()
                    sm.fail_leg2_prepare(next_cmd("fail_leg2_anom_exc"), clock_now, reason=exc.detail)
                except Exception as exc:  # noqa: BLE001 — Leg 2 prepare never clicked submit; recover Leg 1 via storno first, THEN halt!
                    deferred_halt_anomaly = PilotAnomalyCode.UNHANDLED_EXCEPTION
                    deferred_halt_reason = sanitize_pilot_text(f"{type(exc).__name__}: {exc}")[:400]
                    deferred_halt_bm = PILOT_LEG2_BOOKMAKER
                    leg2_outcome_label = "PREPARE_EXCEPTION"
                    try:
                        audit.record_step(
                            bookmaker=PILOT_LEG2_BOOKMAKER,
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
                        deferred_halt_bm = PILOT_LEG2_BOOKMAKER
                        leg2_outcome_label = prep2.anomaly_code.value.upper()
                        sm.fail_leg2_prepare(next_cmd("fail_leg2_anom"), clock_now, reason=deferred_halt_reason)
                    elif prep2.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN) or prep2.live_odds is None:
                        leg2_outcome_label = prep2.status.value
                        sm.fail_leg2_prepare(
                            next_cmd("fail_leg2_prep"),
                            clock_now,
                            reason=prep2.reason or f"leg2_prepare_{prep2.status.value.lower()}",
                        )
                    else:
                        eff_rem_cents: int | None = None
                        l2_status = "open"
                        if prep2.max_stake_cents is not None:
                            if prep2.max_stake_cents < 100:
                                l2_status = "capped_below_1eur"
                            else:
                                eff_rem_cents = (prep2.max_stake_cents // 100) * 100
                        fresh_q2 = LegQuote(
                            bookmaker=PILOT_LEG2_BOOKMAKER,
                            price=prep2.live_odds,
                            outcome=leg2_in.outcome,
                            fixture=leg2_in.fixture,
                            market_id=leg2_in.market_id,
                            selection_id=leg2_in.selection_id,
                            confirmed_at=prep2.observed_at,
                            status=l2_status,
                            currency="EUR",
                            semantics=leg2_in.semantics,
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
                            out_b2 = sm.evaluate_and_begin_leg2_submit(
                                next_cmd("begin_leg2"),
                                clock_now,
                                leg2_quote=fresh_q2,
                                detected_at=opportunity.detected_at,
                                review_approved=True,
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
                                armed2 = f"armed:{attempt_id}:LEG2:{secrets.token_hex(8)}"
                                sub2: PilotSubmitResult = nike.submit_leg(
                                    PilotSubmitRequest(
                                        attempt_id=attempt_id,
                                        execution_id=execution_id,
                                        intent_id=intent2_id,
                                        command_id=next_cmd("submit_leg2"),
                                        leg_role=LegRole.LEG2,
                                        bookmaker=PILOT_LEG2_BOOKMAKER,
                                        stake_cents=s2_sub,
                                        expected_odds=odds2_sub,
                                        min_acceptable_odds=odds2_sub,
                                        submitted_at=leg2_submitted_at,
                                        prepare_token=prep2.prepare_token,
                                        armed_token=armed2,
                                        match_url=leg2_in.match_url,
                                        match_name=match_name,
                                        market=opportunity.market,
                                        selection=leg2_in.selection_name or leg2_in.outcome,
                                        outcome=leg2_in.outcome,
                                        fixture=leg2_in.fixture,
                                        market_id=leg2_in.market_id,
                                        selection_id=leg2_in.selection_id,
                                    ),
                                    dry_run=False,
                                    audit=audit,
                                )
                                clock_now = max(clock_now, sub2.observed_at)
                                has_l2_fill = bool(
                                    sub2.ticket_id and sub2.accepted_cents and sub2.accepted_odds and sub2.accepted_at is not None
                                )
                                if sub2.status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED) and has_l2_fill:
                                    leg2_ticket_id = str(sub2.ticket_id)
                                    leg2_acc_cents = int(sub2.accepted_cents)
                                    leg2_acc_odds = sub2.accepted_odds
                                    # Guard against slight bookmaker clock skew behind local submitted_at
                                    leg2_acc_at = max(float(sub2.accepted_at), float(leg2_submitted_at))
                                    clock_now = max(clock_now, leg2_acc_at)
                                    is_leg2_capped = (sub2.status == PilotSubmitStatus.CAPPED) or (leg2_acc_cents < s2_sub)
                                    leg2_outcome_label = "CAPPED" if is_leg2_capped else "ACCEPTED"

                                    if leg2_acc_cents > s2_sub:
                                        sm.mark_leg2_uncertain(
                                            next_cmd("unc_leg2_over"),
                                            clock_now,
                                            reason=f"leg2_accepted_exceeds_planned:{leg2_acc_cents}>{s2_sub}",
                                        )
                                        sm.reconcile_leg2(
                                            next_cmd("man_leg2_over"),
                                            clock_now,
                                            outcome="manual",
                                            reason=f"leg2_accepted_exceeds_planned:{leg2_acc_cents}>{s2_sub}",
                                        )
                                        guaranteed_net_cents = None
                                    else:
                                        sm.confirm_leg2(
                                            next_cmd("confirm_leg2"),
                                            clock_now,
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
                                        today_cnt = self.store.get_today_live_count(now_ts=clock_now)
                                        roi2_dec = actual_roi_pct(leg1_acc_cents, leg1_acc_odds, leg2_acc_cents, leg2_acc_odds)
                                        roi2_str = f"{roi2_dec:.2f}" if roi2_dec is not None else None
                                        leg2_fill_dict = _build_leg_fill_payload(
                                            attempt_id=attempt_id,
                                            bookmaker=PILOT_LEG2_BOOKMAKER,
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
                                            self._safe_ledger(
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
                                                    "worst_payout_cents": int((guaranteed_net_cents or 0) + leg1_acc_cents + leg2_acc_cents),
                                                    "roi_pct_str": roi2_str,
                                                    "unverified_pilot_override": gate.unverified_pilot_override,
                                                    "daily_count": today_cnt,
                                                    "daily_limit": PILOT_HARD_DAILY_LIMIT,
                                                },
                                            )
                                        self._safe_notify(
                                            "notify_leg2_complete",
                                            match_name,
                                            leg1_ticket_id,
                                            leg2_ticket_id,
                                            int(guaranteed_net_cents or 0),
                                            today_cnt,
                                            PILOT_HARD_DAILY_LIMIT,
                                            leg1_stake_cents=leg1_acc_cents,
                                            leg2_stake_cents=leg2_acc_cents,
                                            leg1_odds=leg1_acc_odds,
                                            leg2_odds=leg2_acc_odds,
                                            market=opportunity.market,
                                            roi_pct_str=roi2_str,
                                            unverified_pilot_override=gate.unverified_pilot_override,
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
                                        # Partial/unhedged Leg 2 -> record real NikeSK spend FIRST, then needs_manual + IMMEDIATE STOP LATCH!
                                        final_anomaly = PilotAnomalyCode.LEG2_UNHEDGED_PARTIAL
                                        final_reason = str(sm.runtime.get("terminal_reason") or "leg2_partial_or_negative_worst_net")
                                        rem_s = _remaining_storno_sec(
                                            leg1_acc_at,
                                            clock_now,
                                            event_start_at=ev_start_l1,
                                            ticket_deadline_at=leg1_ticket_deadline_at,
                                        )
                                        bt_unhedged2: Any = None
                                        if leg1_bt_op_id:
                                            unhedged_payload = _build_leg_fill_payload(
                                                attempt_id=attempt_id,
                                                bookmaker=PILOT_LEG2_BOOKMAKER,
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
                                                    "bookmaker": PILOT_LEG1_BOOKMAKER,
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
                                            bookmaker=PILOT_LEG2_BOOKMAKER,
                                            ticket_id=leg2_ticket_id,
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
                                    leg2_outcome_label = "REJECTED"
                                    if sub2.anomaly_code in CRITICAL_HALT_ANOMALIES:
                                        deferred_halt_anomaly = sub2.anomaly_code
                                        deferred_halt_reason = sub2.reason or sub2.anomaly_code.value
                                        deferred_halt_bm = PILOT_LEG2_BOOKMAKER
                                    sm.reject_leg2(next_cmd("reject_leg2"), clock_now, reason=sub2.reason or "leg2_rejected")
                                else:
                                    # Leg 2 UNCERTAIN -> ZERO retries, DO NOT storno Leg 1 blindly (Leg 2 may have landed!), IMMEDIATE STOP LATCH!
                                    leg2_outcome_label = "UNCERTAIN"
                                    final_anomaly = (
                                        sub2.anomaly_code if sub2.anomaly_code != PilotAnomalyCode.NONE else PilotAnomalyCode.UNCERTAIN
                                    )
                                    final_reason = sub2.reason or "leg2_submit_uncertain"
                                    sm.mark_leg2_uncertain(next_cmd("uncertain_leg2"), clock_now, reason=final_reason)
                                    sm.reconcile_leg2(next_cmd("escalate_leg2_unc"), clock_now, outcome="manual", reason=final_reason)
                                    rem_s = _remaining_storno_sec(
                                        leg1_acc_at,
                                        clock_now,
                                        event_start_at=ev_start_l1,
                                        ticket_deadline_at=leg1_ticket_deadline_at,
                                    )
                                    bt_unc2 = self._safe_ledger(
                                        "record_submit_uncertain",
                                        {
                                            "audit_attempt_id": attempt_id,
                                            "bookmaker": PILOT_LEG2_BOOKMAKER,
                                            "phase": "LEG2",
                                            "stake_cents": s2_sub,
                                            "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                                            "submitted_us": _sec_to_us(leg2_submitted_at, max_ts=self._now()),
                                            "reason": final_reason,
                                            "sport": opportunity.sport or "other",
                                            "home": opportunity.home or leg2_in.home or "Home",
                                            "away": opportunity.away or leg2_in.away or "Away",
                                            "canonical_market": opportunity.market or "unknown",
                                            "outcome": leg2_in.outcome,
                                            "description": leg2_in.selection_name or leg2_in.outcome,
                                            "leg1_op_id": leg1_bt_op_id,
                                            "unverified_pilot_override": gate.unverified_pilot_override,
                                            "fixture": leg2_in.fixture,
                                            "market_id": leg2_in.market_id,
                                            "selection_id": leg2_in.selection_id,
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
                                                "bookmaker": PILOT_LEG1_BOOKMAKER,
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
                                        bookmaker=PILOT_LEG2_BOOKMAKER,
                                        ticket_id=leg1_ticket_id,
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
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    audit_attempt_id=attempt_id,
                )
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
                    rem_s = _remaining_storno_sec(
                        leg1_acc_at,
                        clock_now,
                        event_start_at=ev_start_l1,
                        ticket_deadline_at=leg1_ticket_deadline_at,
                    )
                    if leg1_bt_op_id and leg1_bt_ticket_id:
                        self._safe_ledger(
                            "record_needs_manual",
                            {
                                "audit_attempt_id": attempt_id,
                                "leg1_op_id": leg1_bt_op_id,
                                "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                "leg1_ticket_id": leg1_ticket_id,
                                "bookmaker": PILOT_LEG1_BOOKMAKER,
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
                        bookmaker=PILOT_LEG1_BOOKMAKER,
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
                cres: PilotCancelResult = fortuna.cancel_leg_online(
                    CancelTicketRequest(
                        execution_id=execution_id,
                        intent_id=intent_st_id,
                        command_id=next_cmd("cancel_leg1"),
                        bookmaker=PILOT_LEG1_BOOKMAKER,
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
                clock_now = max(clock_now, cres.observed_at)
                storno_confirmed, storno_status_label, st_anom, st_reason = self._handle_storno_result(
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
                        self._safe_ledger(
                            "record_leg1_storno_confirmed",
                            {
                                "audit_attempt_id": attempt_id,
                                "leg1_op_id": leg1_bt_op_id,
                                "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                "leg1_ticket_id": leg1_ticket_id,
                                "bookmaker": PILOT_LEG1_BOOKMAKER,
                                "refunded_cents": int(lr_dict["refunded_cents"]),
                                "cancelled_us": _sec_to_us(float(cp_dict["cancelled_at"]), max_ts=self._now()),
                                "refunded_us": _sec_to_us(float(lr_dict["confirmed_at"]), max_ts=self._now()),
                                "cancellation_ref": str(cp_dict["cancellation_ref"]),
                                "ledger_refund_ref": str(lr_dict["ledger_entry_id"]),
                                "reason": storno_reason_in,
                            },
                        )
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
                    rem_s = _remaining_storno_sec(
                        leg1_acc_at,
                        clock_now,
                        event_start_at=ev_start_l1,
                        ticket_deadline_at=leg1_ticket_deadline_at,
                    )
                    if leg1_bt_op_id and leg1_bt_ticket_id:
                        self._safe_ledger(
                            "record_needs_manual",
                            {
                                "audit_attempt_id": attempt_id,
                                "leg1_op_id": leg1_bt_op_id,
                                "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                "leg1_ticket_id": leg1_ticket_id,
                                "bookmaker": PILOT_LEG1_BOOKMAKER,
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
                        bookmaker=PILOT_LEG1_BOOKMAKER,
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
            if isinstance(exc, PilotAdapterAnomalyError):
                final_anomaly = exc.anomaly_code
                err_bm = exc.bookmaker
                final_reason = exc.detail
            else:
                final_anomaly = PilotAnomalyCode.UNHANDLED_EXCEPTION
                err_bm = None
                final_reason = sanitize_pilot_text(f"{type(exc).__name__}: {exc}")[:400]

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
                leg1_acc_at,
                clock_now,
                event_start_at=leg1_in.event_start_at if leg1_in.event_start_at is not None else opportunity.event_start_at,
                ticket_deadline_at=leg1_ticket_deadline_at,
            )
            bt_unc_leg2: Any = None
            if was_leg1_submitting and not is_dry_run and leg1_bt_op_id is None:
                self._safe_ledger(
                    "record_submit_uncertain",
                    {
                        "audit_attempt_id": attempt_id,
                        "bookmaker": PILOT_LEG1_BOOKMAKER,
                        "phase": "LEG1",
                        "stake_cents": planned_s1,
                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                        "submitted_us": _sec_to_us(leg1_submitted_at, max_ts=self._now()),
                        "reason": final_reason,
                        "sport": opportunity.sport or "other",
                        "home": opportunity.home or leg1_in.home or "Home",
                        "away": opportunity.away or leg1_in.away or "Away",
                        "canonical_market": opportunity.market or "unknown",
                        "outcome": leg1_in.outcome,
                        "description": leg1_in.selection_name or leg1_in.outcome,
                        "unverified_pilot_override": gate.unverified_pilot_override,
                        "fixture": leg1_in.fixture,
                        "market_id": leg1_in.market_id,
                        "selection_id": leg1_in.selection_id,
                        "observed_ticket_id": leg1_ticket_id,
                    },
                )
            elif was_leg2_submitting and not is_dry_run:
                bt_unc_leg2 = self._safe_ledger(
                    "record_submit_uncertain",
                    {
                        "audit_attempt_id": attempt_id,
                        "bookmaker": PILOT_LEG2_BOOKMAKER,
                        "phase": "LEG2",
                        "stake_cents": s2_sub,
                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                        "submitted_us": _sec_to_us(leg2_submitted_at, max_ts=self._now()),
                        "reason": final_reason,
                        "sport": opportunity.sport or "other",
                        "home": opportunity.home or leg2_in.home or "Home",
                        "away": opportunity.away or leg2_in.away or "Away",
                        "canonical_market": opportunity.market or "unknown",
                        "outcome": leg2_in.outcome,
                        "description": leg2_in.selection_name or leg2_in.outcome,
                        "leg1_op_id": leg1_bt_op_id,
                        "unverified_pilot_override": gate.unverified_pilot_override,
                        "fixture": leg2_in.fixture,
                        "market_id": leg2_in.market_id,
                        "selection_id": leg2_in.selection_id,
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
                        "bookmaker": PILOT_LEG1_BOOKMAKER,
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
            self._trigger_halt(
                code=final_anomaly,
                reason=final_reason,
                now_ts=clock_now,
                attempt_id=attempt_id,
                bookmaker=err_bm,
                ticket_id=leg1_ticket_id,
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
    ) -> tuple[bool, str, PilotAnomalyCode, str]:
        """Validate storno response + strict dual-proof confirmation (0 retries on UNCERTAIN)."""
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
            return (False, "STORNO_FAILED", anom, reason)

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
            return (False, label, anom, reason)

        # PilotCancelStatus.CANCELLED -> strictly require BOTH independent proofs!
        ev: DualProofCancellationEvidence = cres.evidence
        if ev.has_cancellation_proof and ev.has_ledger_refund:
            try:
                ev.validate_complete(
                    ticket_id=leg1_ticket_id,
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    expected_refund_cents=leg1_acc_cents,
                    accepted_at=leg1_acc_at,
                )
                sm.confirm_storno(
                    next_cmd("confirm_storno"),
                    clock_now,
                    cancellation_proof=ev.cancellation_proof,
                    ledger_refund=ev.ledger_refund,
                    balance_delta=ev.balance_delta,
                )
                return (True, "CONFIRMED", PilotAnomalyCode.NONE, "storno_confirmed_dual_proof")
            except (BalanceDeltaInsufficientError, StornoConfirmationError) as exc:
                reason = f"dual_proof_invalid:{exc}"
                sm.escalate_to_manual(next_cmd("esc_storno_bad_proof"), clock_now, reason=reason)
                return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason)

        if ev.has_cancellation_proof and not ev.has_ledger_refund:
            # Durably record CancellationProof, transition to STORNO_UNCERTAIN, and perform bounded
            # READ-ONLY ledger credit polls (NEVER re-calling cancel_leg_online!).
            try:
                assert ev.cancellation_proof is not None
                sm.record_cancellation_proof(next_cmd("rec_cancel_proof"), clock_now, ev.cancellation_proof)
            except (BalanceDeltaInsufficientError, StornoConfirmationError) as exc:
                reason = f"invalid_cancellation_proof:{exc}"
                sm.escalate_to_manual(next_cmd("esc_bad_cancel_proof"), clock_now, reason=reason)
                return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason)

            sm.mark_storno_uncertain(next_cmd("storno_await_ledger"), clock_now, reason="awaiting_ledger_refund")
            for poll_idx in range(self.max_storno_proof_polls):
                qres = fortuna.query_ticket_status(
                    TicketStatusRequest(
                        execution_id=execution_id,
                        intent_id=f"{execution_id}:STORNO",
                        bookmaker=PILOT_LEG1_BOOKMAKER,
                        queried_at=clock_now,
                        ticket_id=leg1_ticket_id,
                        expected_stake_cents=leg1_acc_cents,
                        for_cancellation=True,
                    ),
                    audit=audit,
                )
                clock_now = max(clock_now, qres.observed_at)
                if qres.anomaly_code in CRITICAL_HALT_ANOMALIES:
                    reason = qres.reason or qres.anomaly_code.value
                    sm.reconcile_storno(next_cmd("esc_poll_anomaly"), clock_now, escalate_reason=reason)
                    return (False, "STORNO_UNCERTAIN", qres.anomaly_code, reason)
                if qres.status == TicketStatus.CANCELLED and qres.dual_proof is not None and qres.dual_proof.has_ledger_refund:
                    try:
                        sm.reconcile_storno(
                            next_cmd(f"reconcile_storno_{poll_idx}"),
                            clock_now,
                            cancellation_proof=qres.dual_proof.cancellation_proof,
                            ledger_refund=qres.dual_proof.ledger_refund,
                            balance_delta=qres.dual_proof.balance_delta,
                        )
                        return (True, "CONFIRMED", PilotAnomalyCode.NONE, "storno_reconciled_dual_proof")
                    except (BalanceDeltaInsufficientError, StornoConfirmationError) as exc:
                        reason = f"delayed_ledger_proof_invalid:{exc}"
                        sm.reconcile_storno(next_cmd("esc_delayed_proof"), clock_now, escalate_reason=reason)
                        return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason)

            reason = "missing_independent_ledger_refund_confirmation"
            sm.reconcile_storno(next_cmd("esc_no_ledger_proof"), clock_now, escalate_reason=reason)
            return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason)

        # Balance-delta-only OR ledger-only without ticket proof OR empty evidence -> REJECT & HALT!
        reason = (
            "balance_delta_only_insufficient"
            if ev.has_balance_delta_only
            else "missing_explicit_ticket_cancellation_proof"
        )
        sm.escalate_to_manual(next_cmd("esc_storno_no_dual"), clock_now, reason=reason)
        return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason)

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
    ) -> PilotAttemptResult:
        tot_cents: int | None = None
        if leg1_acc_cents is not None and leg2_acc_cents is not None:
            tot_cents = leg1_acc_cents + leg2_acc_cents
        elif leg1_acc_cents is not None:
            tot_cents = leg1_acc_cents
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
            meta={
                "unverified_pilot_override": gate.unverified_pilot_override,
                "unverified_override_reasons": list(gate.unverified_override_reasons),
                "storno_triggered": storno_triggered,
                "storno_confirmed": storno_confirmed,
            },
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
            blocks=gate.blocks,
            unverified_pilot_override=gate.unverified_pilot_override,
            unverified_override_reasons=gate.unverified_override_reasons,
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
        )


__all__ = [
    "PilotEngine",
    "PilotGate",
    "solve_whole_euro_pilot_stakes",
]
