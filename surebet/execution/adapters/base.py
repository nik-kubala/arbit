"""Active browser execution adapter base class, PilotArmGuard, and dual-proof storno verifier.

Implements the five core browser execution operations for logged-in Phase B bookmakers:
1. ``check_session_health(...) -> SessionHealthResult``
2. ``prepare_leg(match_url, market, selection, stake_eur, min_acceptable_odds, ...) -> PrepareLegResult``
3. ``submit_leg(prepared_leg, ..., dry_run=True) -> SubmitLegResult``
4. ``cancel_leg_online(ticket_id, ..., dry_run=True) -> StornoResult``
5. ``query_ticket_status(ticket_id, ...) -> TicketQueryResult``

Hard safety invariants enforced fail-closed:
- ``dry_run=True`` is ALWAYS the default on ``submit_leg`` and ``cancel_leg_online``.
- ``dry_run=False`` refuses (raises ``PilotLockError`` / ``KillSwitchEngagedError``)
  unless an explicitly armed ``PilotArmGuard`` is provided and verified against
  ``KillSwitch`` and ``PHASE_B_READONLY_ONLY``.
- Zero blind retries on ``submit_leg`` / ``cancel_leg_online`` timeouts, drops, reloads,
  or modal ambiguity -> returns ``UNCERTAIN`` with full forensic screenshots & DOM.
- Mandatory dual-proof storno verification (``ticket_id_cancelled_proof`` + independent
  ``ledger_credit_proof``); balance delta alone NEVER confirms cancellation.
- Exact ``Decimal`` odds & integer EUR/cent arithmetic (ZERO float drift).
- ZERO DOM mutation for red-ring screenshot overlays (coordinates are passed to
  ``AuditRecorder``, which draws ONLY on the saved PNG copy).
"""
from __future__ import annotations

import inspect
import json
import math
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from functools import wraps
try:
    from enum import StrEnum as _StrEnum
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    class _StrEnum(str, Enum):
        def __str__(self) -> str:
            return self.value
from pathlib import Path
from types import MappingProxyType
from typing import Any, Optional
from urllib.parse import urljoin

from ..adapter import (
    BookmakerExecutionAdapter,
    CancelStatus,
    CancelTicketRequest,
    CancelTicketResult,
    DualProofCancellationEvidence,
    ExecutionMode,
    KillSwitch,
    KillSwitchEngagedError,
    LiveExecutionDisabledError,
    PrepareLegRequest,
    PrepareLegResult as CorePrepareLegResult,
    PrepareStatus,
    SubmitLegRequest,
    SubmitLegResult as CoreSubmitLegResult,
    SubmitStatus,
    TicketStatus,
    TicketStatusRequest,
    TicketStatusResult,
    cents_to_decimal_eur,
    coerce_exact_odds,
)
from ...session_balance import (
    BALANCE_ATTRIBUTES, MAX_SESSION_NODES, UNBOUND_ATTRIBUTES, read_session_balance, session_denied,
)
from ..audit import AuditRecorder, VALID_AUDIT_ACTIONS
from ..journal import BalanceDeltaInsufficientError, ExecutionError, StornoConfirmationError
from ..readers.models import (
    AccessGateKind,
    AccessGateVerdict,
    DualProofRefundObservation,
    GENERIC_ALERT_SELECTORS as _GENERIC_ALERT_SELECTORS,
    LedgerCreditProof,
    PHASE_B_READONLY_ONLY_ENV,
    RefundAlertDetached,
    RefundNodeDetached,
    RefundRowsEmpty,
    StakeCapBanner,
    TicketIdCancelledProof,
    TicketReadStatus,
    active_refund_ticket,
    parse_countdown_seconds,
    parse_eur_cents,
    parse_odds_decimal,
    parse_stake_cap_text,
    parse_ticket_status,
    pilot_cancelled_proof,
    complete_empty_ledger,
    refund_attributes,
    refund_banner_text,
    refund_error_code,
    refund_field,
    refund_nodes,
    refund_text,
    refund_ticket_snapshots,
    refund_visible,
    require_clear_refund_view,
    scan_refund_rows,
    sanitize_payload,
    sanitize_text,
    uses_pilot_refund_contract,
)
from ..readers.selectors import (
    BALANCE_DELTA_SELECTORS,
    CANCELLATION_REF_SUBSELECTORS,
    LEDGER_AMOUNT_SUBSELECTORS,
    LEDGER_DESCRIPTION_SUBSELECTORS,
    LEDGER_ENTRY_ID_SUBSELECTORS,
    LEDGER_TICKET_ID_SUBSELECTORS,
    TICKET_ID_SUBSELECTORS,
    TICKET_ODDS_SUBSELECTORS,
    TICKET_STAKE_SUBSELECTORS,
    TICKET_STATUS_SUBSELECTORS,
)
from ..readers import waf
from ...session_evidence import check_navigation, http_problem, marker_problem
from ..readers.waf import _extract_response_meta, detect_access_gate
from ..state_machine import PHASE_B_LIVE_EXECUTION_ENV, ProviderOutcomeProof, validate_refund_finality
from ..storno import canonical_bookmaker, evaluate_storno_window, get_storno_rule
from .driver import (
    ActiveCdpClient,
    ActiveCdpElement,
    ActiveCdpPageDriver,
    PlaywrightElement,
    PlaywrightPageDriver,
    BrowserDriver,
    BrowserDriverError,
    BrowserElement,
    ElementClickInterceptedError,
    NavigationResponse,
    ReadOnlyDriverPageView,
    UnsafeNavigationUrlError,
    assert_safe_http_url,
    ensure_driver,
)

_GUARD_ERRORS: tuple[type[Exception], ...] = (BrowserDriverError, TimeoutError)
try:
    from playwright.sync_api import Error as PlaywrightError
except ImportError:  # CDP-only installation
    pass
else:
    _GUARD_ERRORS += (PlaywrightError,)

# Diagnostic cover identification, read-only, run only after a hit-target refusal through
# the refused element's own session. Static shapes only (tag / computed position /
# z-index); never class names, text, ids, URLs, attribute values or input data.
_COVER_READ_JS = (
    "function(pt) {"
    " const clean = (n) => {"
    " if (!n || n.nodeType !== 1) return null;"
    " const cs = getComputedStyle(n);"
    " return {tag: String(n.tagName || '').toLowerCase(),"
    " position: String(cs.position || ''), z_index: String(cs.zIndex || '')};"
    " };"
    " let hit = null;"
    " try { hit = document.elementFromPoint(pt[0], pt[1]); } catch (e) { return null; }"
    " if (!hit) return null;"
    " const isTarget = hit === this || this.contains(hit);"
    " let anchor = null;"
    " for (let x = hit; x && x.nodeType === 1;"
    " x = x.parentElement || (x.getRootNode ? x.getRootNode().host : null)) {"
    " const p = getComputedStyle(x).position;"
    " if (p === 'fixed' || p === 'sticky') { anchor = x; break; }"
    " if (x === document.body || x === document.documentElement) break;"
    " }"
    " return {cover: isTarget ? null : clean(hit),"
    " anchor: isTarget ? null : clean(anchor), is_target: isTarget};"
    "}"
)

SELECTOR_STATUS_PROVISIONAL: str = "provisional_pending_live_dom"
SELECTOR_STATUS_VERIFIED_LIVE_R21: str = "verified_live_r21"
SELECTOR_STATUS_HYBRID_LIVE_R21: str = "verified_live_r21_public_and_provisional_auth"

_EMPTY_META: Mapping[str, Any] = MappingProxyType({})
_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSEY_FLAGS: frozenset[str] = frozenset({"", "0", "false", "no", "off"})

_TWO_FA_SELECTORS: tuple[str, ...] = (
    'input[autocomplete="one-time-code"]',
    '[data-test*="2fa"]',
    '[data-test*="otp"]',
    '[data-test*="mfa"]',
    '[data-atid*="2fa"]',
    '[data-atid*="otp"]',
    '[data-gate="2fa"]',
    '[data-gate="mfa"]',
    ".two-factor-modal",
    ".otp-modal",
    ".mfa-challenge",
)

_TWO_FA_TEXT_MARKERS: tuple[str, ...] = (
    "dvojfaktorové overenie",
    "dvojfaktorove overenie",
    "two-factor authentication",
    "2-step verification",
    "overovací kód",
    "overovaci kod",
    "verifikačný kód",
    "verifikacny kod",
    "zadajte sms kód",
    "zadajte sms kod",
    "enter verification code",
    "enter one-time code",
    "authenticator code",
    "potvrďte prihlásenie",
    "potvrdte prihlasenie",
)

_DEFAULT_SUBMIT_REJECT_PATTERNS: tuple[str, ...] = (
    "zamietnut",
    "odmietnut",
    "neprijat",
    "nebola prijat",
    "nebol prijat",
    "kurz sa zmenil",
    "zmena kurzu",
    "zmenený kurz",
    "zmeneny kurz",
    "nedostatok prostriedkov",
    "nedostatočný zostatok",
    "nedostatocny zostatok",
    "prekročený limit",
    "prekroceny limit",
    "stávka zamietnutá",
    "stavka zamietnuta",
    "bet rejected",
    "ticket rejected",
    "odds changed",
    "insufficient funds",
    "stake limit exceeded",
)

_DEFAULT_STORNO_REJECT_PATTERNS: tuple[str, ...] = (
    "storno nie je možné",
    "storno nie je mozne",
    "nie je možné stornovať",
    "nie je mozne stornovat",
    "čas na storno vypršal",
    "cas na storno vyprsal",
    "storno vypršalo",
    "storno vyprsalo",
    "storno zamietnuté",
    "storno zamietnute",
    "tiket nie je možné zrušiť",
    "tiket nie je mozne zrusit",
    "cancellation rejected",
    "cancellation unavailable",
    "storno window expired",
    "storno failed",
)

_SUBMIT_TRAP_LABEL_RE = re.compile(
    r"^(?:poda[tť](?:\s+tiket|\s+st[aá]vku)?|stavi[tť]|vsadi[tť]|place\s+bet|submit(?:\s+bet)?|"
    r"storno(?:va[tť])?|zru[sš]i[tť]\s+tiket|cancel\s+(?:bet|ticket))$",
    re.IGNORECASE,
)

_BENIGN_ODDS_ACCEPT_PHRASES: tuple[str, ...] = (
    "prijať zmenu kurzu",
    "prijat zmenu kurzu",
    "prijať zmeny kurzov",
    "prijat zmeny kurzov",
    "prijať akúkoľvek zmenu kurzu",
    "prijat akukolvek zmenu kurzu",
    "prijať vyšší kurz",
    "prijat vyssi kurz",
    "accept odds change",
    "accept any odds change",
    "accept higher odds",
)

_LEDGER_DEBIT_ATTR_MARKERS: tuple[str, ...] = (
    "debit",
    "bet-debit",
    "bet_debit",
    "stake-debit",
    "stake_debit",
    "bet_placed",
    "bet-placed",
    "wager",
    "outflow",
    "negative",
    "minus",
    "withdrawal",
    "charge",
)

_LEDGER_DEBIT_DESC_MARKERS: tuple[str, ...] = (
    "debit",
    "podanie tiketu",
    "vklad na tiket",
    "stávka podaná",
    "stavka podana",
    "bet placed",
    "stake debit",
)

_LEDGER_CREDIT_DESC_MARKERS: tuple[str, ...] = (
    "storno",
    "vrátenie",
    "vratenie",
    "refund",
    "credit",
    "zrušenie",
    "zrusenie",
    "cancel",
)


class _IncompleteCancellation(StornoConfirmationError):
    """Cancellation label without a complete provider receipt. Stop polling."""


class _StornoWindowExpired(BrowserDriverError):
    """The original ticket deadline elapsed during a passive observation."""


class _ConfirmationTarget:
    """Track DOM identity independently of a selector's current first match."""

    def __init__(self, button: BrowserElement):
        self.button = button
        self.handle = None
        if isinstance(button, PlaywrightElement) and hasattr(button, "_locator"):
            self.handle = button._locator.element_handle(timeout=1000)
            scope = _hit_proofs.get()
            if self.handle is None or scope is None:
                raise BrowserDriverError("storno_confirm_target_unverified")
            scope[0].callback(self._dispose)

    def _dispose(self):
        with suppress(Exception):
            self.handle.dispose()

    def matches(self, candidate: BrowserElement) -> bool:
        if self.handle is not None:
            return (isinstance(candidate, PlaywrightElement)
                    and candidate._locator.evaluate("(el, observed) => el === observed",
                                                    self.handle, timeout=1000) is True)
        if isinstance(self.button, ActiveCdpElement):
            return (isinstance(candidate, ActiveCdpElement)
                    and candidate.session_identity() == self.button.session_identity())
        return candidate is self.button


class PilotLockError(LiveExecutionDisabledError):
    """Raised fail-closed whenever live submit/storno is attempted without a verified armed PilotArmGuard."""


class AnomalyCode(_StrEnum):
    """Cross-branch locked anomaly codes (aligned with ``AG-PILOT-CORE`` & ``AG-UI-SESSIONS``)."""

    NONE = "NONE"
    UNCERTAIN = "UNCERTAIN"
    LOGGED_OUT = "LOGGED_OUT"
    CHALLENGE_2FA_CAPTCHA = "CHALLENGE_2FA_CAPTCHA"
    ACCESS_DENIED_WAF = "ACCESS_DENIED_WAF"
    PROXY_ERROR = "PROXY_ERROR"
    INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"
    DOM_SELECTOR_MISSING = "DOM_SELECTOR_MISSING"
    STORNO_WINDOW_EXPIRED = "STORNO_WINDOW_EXPIRED"
    STORNO_FAILED = "STORNO_FAILED"
    STORNO_UNVERIFIED = "STORNO_UNVERIFIED"
    UNHANDLED_EXCEPTION = "UNHANDLED_EXCEPTION"
    OPERATOR_EMERGENCY_STOP = "OPERATOR_EMERGENCY_STOP"


class SessionHealthStatus(_StrEnum):
    """Canonical session health status aligned 1:1 with ``check-session``, ``AG-PILOT-CORE``, & ``AG-UI-SESSIONS``."""

    LOGGED_IN = "logged_in"
    LOGGED_OUT = "logged_out"
    NEEDS_ATTENTION = "needs_attention"
    LOGIN_IN_PROGRESS = "login_in_progress"


class AdapterPrepareStatus(_StrEnum):
    """Fail-closed status of ``BaseBrowserExecutionAdapter.prepare_leg``."""

    READY = "READY"
    ODDS_DROPPED = "ODDS_DROPPED"
    STAKE_CAPPED = "STAKE_CAPPED"
    INVALID_STAKE = "INVALID_STAKE"
    INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"
    BETSLIP_NOT_EMPTY = "BETSLIP_NOT_EMPTY"
    SELECTION_NOT_FOUND = "SELECTION_NOT_FOUND"
    SELECTION_AMBIGUOUS = "SELECTION_AMBIGUOUS"
    SELECTION_SUSPENDED = "SELECTION_SUSPENDED"
    PAYOUT_MISMATCH = "PAYOUT_MISMATCH"
    SESSION_UNHEALTHY = "SESSION_UNHEALTHY"
    SUBMIT_UNAVAILABLE = "SUBMIT_UNAVAILABLE"
    NAVIGATION_ERROR = "NAVIGATION_ERROR"
    ERROR = "ERROR"


class AdapterSubmitStatus(_StrEnum):
    """Fail-closed status of ``BaseBrowserExecutionAdapter.submit_leg``."""

    ACCEPTED = "ACCEPTED"
    CAPPED = "CAPPED"
    REJECTED = "REJECTED"
    DRY_RUN_HALT = "DRY_RUN_HALT"
    ABORTED = "ABORTED"
    UNCERTAIN = "UNCERTAIN"


class StornoStatus(_StrEnum):
    """Fail-closed status of ``BaseBrowserExecutionAdapter.cancel_leg_online``."""

    STORNO_CONFIRMED = "STORNO_CONFIRMED"
    CANCELLED = "CANCELLED"  # Receipt only; outstanding credit, no release of exposure.
    DRY_RUN_HALT = "DRY_RUN_HALT"
    STORNO_FAILED = "STORNO_FAILED"
    STORNO_UNVERIFIED = "STORNO_UNVERIFIED"
    UNCERTAIN = "UNCERTAIN"


# ---------------------------------------------------------------------------
# Strict Master Pilot Arm Guard
# ---------------------------------------------------------------------------


DEFAULT_PILOT_MAX_STAKE_EUR: int = 15


@dataclass(frozen=True)
class PilotArmGuard:
    """Explicit master pilot lock gate required for ``dry_run=False`` submit/storno.

    Defaults to DISARMED (``allow_live_submit=False``), enforces
    ``PHASE_B_LIVE_EXECUTION`` fail-closed and ``PHASE_B_READONLY_ONLY != 1``,
    and defaults ``max_stake_eur=15``. Any ``dry_run=False`` call without an
    explicitly armed guard raises ``PilotLockError`` or ``KillSwitchEngagedError``
    before any click is performed.
    """

    allow_live_submit: bool = False
    arm_token: str = ""
    armed_by: str = ""
    reason: str = ""
    kill_switch: KillSwitch = field(default_factory=KillSwitch)
    pilot_lock_file: Optional[Path | str] = None
    require_env_var: str = PHASE_B_LIVE_EXECUTION_ENV
    allowed_bookmakers: tuple[str, ...] = ()
    max_stake_eur: Optional[int] = DEFAULT_PILOT_MAX_STAKE_EUR
    expires_at: Optional[float] = None
    allow_storno_when_kill_switch_engaged: bool = False
    env: Optional[Mapping[str, str]] = None

    def __post_init__(self) -> None:
        if type(self.allow_live_submit) is not bool:
            raise TypeError("PilotArmGuard.allow_live_submit must be a strict bool")
        if type(self.allow_storno_when_kill_switch_engaged) is not bool:
            raise TypeError("PilotArmGuard.allow_storno_when_kill_switch_engaged must be a strict bool")
        if not isinstance(self.kill_switch, KillSwitch):
            raise TypeError("PilotArmGuard.kill_switch must be a KillSwitch")
        if not isinstance(self.require_env_var, str) or not self.require_env_var.strip():
            raise ValueError("PilotArmGuard.require_env_var must be a non-empty environment variable name")
        object.__setattr__(self, "require_env_var", self.require_env_var.strip())
        if self.max_stake_eur is not None:
            if isinstance(self.max_stake_eur, bool) or not isinstance(self.max_stake_eur, int) or self.max_stake_eur <= 0:
                raise ValueError("PilotArmGuard.max_stake_eur must be a positive int or None")
        if self.expires_at is not None:
            if isinstance(self.expires_at, bool) or not isinstance(self.expires_at, (int, float)) or not math.isfinite(float(self.expires_at)):
                raise ValueError("PilotArmGuard.expires_at must be a finite timestamp or None")
        if self.allowed_bookmakers:
            norm_books = tuple(canonical_bookmaker(b) for b in self.allowed_bookmakers)
            object.__setattr__(self, "allowed_bookmakers", norm_books)

    @property
    def is_armed(self) -> bool:
        return bool(self.allow_live_submit and self.arm_token.strip())

    @classmethod
    def disarmed(cls, *, kill_switch: Optional[KillSwitch] = None) -> PilotArmGuard:
        return cls(
            allow_live_submit=False,
            arm_token="",
            kill_switch=kill_switch if kill_switch is not None else KillSwitch(),
        )

    @classmethod
    def armed(
        cls,
        *,
        arm_token: str,
        armed_by: str = "operator",
        reason: str = "pilot_armed",
        kill_switch: Optional[KillSwitch] = None,
        pilot_lock_file: Optional[Path | str] = None,
        require_env_var: str = PHASE_B_LIVE_EXECUTION_ENV,
        allowed_bookmakers: Sequence[str] = (),
        max_stake_eur: Optional[int] = DEFAULT_PILOT_MAX_STAKE_EUR,
        expires_at: Optional[float] = None,
        allow_storno_when_kill_switch_engaged: bool = False,
        env: Optional[Mapping[str, str]] = None,
    ) -> PilotArmGuard:
        if not isinstance(arm_token, str) or not arm_token.strip():
            raise PilotLockError("PilotArmGuard.armed() requires a non-empty arm_token")
        return cls(
            allow_live_submit=True,
            arm_token=arm_token.strip(),
            armed_by=str(armed_by or "operator").strip(),
            reason=str(reason or "pilot_armed").strip(),
            kill_switch=kill_switch if kill_switch is not None else KillSwitch(),
            pilot_lock_file=pilot_lock_file,
            require_env_var=require_env_var,
            allowed_bookmakers=tuple(allowed_bookmakers),
            max_stake_eur=max_stake_eur,
            expires_at=expires_at,
            allow_storno_when_kill_switch_engaged=allow_storno_when_kill_switch_engaged,
            env=env,
        )

    def _verify_pilot_lock_file(self) -> None:
        if self.pilot_lock_file is None:
            return
        p = Path(self.pilot_lock_file)
        try:
            st = os.lstat(str(p))
        except FileNotFoundError as exc:
            raise PilotLockError(f"Pilot lock file missing: {p}") from exc
        except OSError as exc:
            raise PilotLockError(f"Pilot lock file unreadable: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise PilotLockError(f"Pilot lock file must be a regular non-symlink file: {p}")
        try:
            raw = p.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise PilotLockError(f"Failed reading pilot lock file: {exc}") from exc
        if not raw:
            raise PilotLockError("Pilot lock file is empty (fail closed)")
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise PilotLockError("Pilot lock file contains invalid JSON (fail closed)") from exc
            if not isinstance(parsed, Mapping) or parsed.get("armed") is not True:
                raise PilotLockError("Pilot lock file JSON does not have armed=true")
            file_token = parsed.get("arm_token")
            if file_token is not None and not secrets.compare_digest(
                str(file_token).strip(), self.arm_token.strip()
            ):
                raise PilotLockError("Pilot lock file arm_token mismatch")
            return
        low = raw.lower()
        if low in ("armed", "1", "true", "yes", "on"):
            return
        raise PilotLockError(f"Pilot lock file is not armed (state={low[:32]!r})")

    def assert_armed(
        self,
        *,
        bookmaker: str,
        operation: str,
        stake_eur: Optional[int] = None,
        now_ts: Optional[float] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Verify EVERY lock condition fail-closed or raise ``PilotLockError`` / ``KillSwitchEngagedError``."""
        eff_env: Mapping[str, str] = env if env is not None else (self.env if self.env is not None else os.environ)
        canonical_bm = canonical_bookmaker(bookmaker)
        now = float(now_ts) if now_ts is not None else time.time()

        # 1. PHASE_B_READONLY_ONLY always forbids any live submit/storno click.
        raw_ro = eff_env.get(PHASE_B_READONLY_ONLY_ENV)
        if raw_ro is not None:
            norm_ro = str(raw_ro).strip().lower()
            if norm_ro in _TRUTHY_FLAGS or norm_ro not in _FALSEY_FLAGS:
                raise PilotLockError(
                    f"{operation!r} refused: {PHASE_B_READONLY_ONLY_ENV}={raw_ro!r} forbids active submit/storno"
                )

        # 2. Kill-switch check (mandatory unless explicit emergency storno override).
        is_storno = operation == "cancel_leg_online"
        if not (is_storno and self.allow_storno_when_kill_switch_engaged):
            self.kill_switch.assert_clear(env=eff_env)

        # 3. Explicit boolean arm + non-empty arm token.
        if self.allow_live_submit is not True:
            raise PilotLockError(
                f"{operation!r} refused: PilotArmGuard.allow_live_submit is False (dry_run=True default)"
            )
        if not isinstance(self.arm_token, str) or not self.arm_token.strip():
            raise PilotLockError(f"{operation!r} refused: PilotArmGuard.arm_token is empty")

        # 4. Optional expiration check.
        if self.expires_at is not None and now > float(self.expires_at):
            raise PilotLockError(f"{operation!r} refused: PilotArmGuard arm token expired")

        # 5. Optional lock file check.
        self._verify_pilot_lock_file()

        # 6. Mandatory PHASE_B_LIVE_EXECUTION fail-closed env check (+ any extra require_env_var).
        raw_live = eff_env.get(PHASE_B_LIVE_EXECUTION_ENV)
        if raw_live is None or str(raw_live).strip().lower() not in _TRUTHY_FLAGS:
            raise PilotLockError(
                f"{operation!r} refused: required env lock {PHASE_B_LIVE_EXECUTION_ENV!r} is not armed"
            )
        if self.require_env_var and self.require_env_var != PHASE_B_LIVE_EXECUTION_ENV:
            raw_req = eff_env.get(self.require_env_var)
            if raw_req is None or str(raw_req).strip().lower() not in _TRUTHY_FLAGS:
                raise PilotLockError(
                    f"{operation!r} refused: required env lock {self.require_env_var!r} is not armed"
                )

        # 7. Optional bookmaker allowlist check.
        if self.allowed_bookmakers and canonical_bm not in self.allowed_bookmakers:
            raise PilotLockError(
                f"{operation!r} refused: bookmaker {canonical_bm!r} not in PilotArmGuard.allowed_bookmakers"
            )

        # 8. Optional hard stake ceiling check.
        if self.max_stake_eur is not None and stake_eur is not None:
            if isinstance(stake_eur, bool) or not isinstance(stake_eur, int) or stake_eur <= 0:
                raise PilotLockError(f"{operation!r} refused: invalid stake_eur {stake_eur!r}")
            if stake_eur > self.max_stake_eur:
                raise PilotLockError(
                    f"{operation!r} refused: stake_eur={stake_eur} exceeds PilotArmGuard.max_stake_eur={self.max_stake_eur}"
                )


# ---------------------------------------------------------------------------
# Active Selector Registry Dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActiveSelectorMap:
    """Structured active execution selector registry for a bookmaker.

    Every selector family is centralized here so live DOM updates from
    ``/tmp/ag-main-r21-logged-in-dom.md`` bind cleanly in one place with
    explicit ``selector_status`` provenance.
    """

    bookmaker: str
    selector_status: str = SELECTOR_STATUS_PROVISIONAL
    dom_source: str = ""
    default_tickets_url: str = ""
    default_ledger_url: str = ""

    # Session health & logged-in / logged-out / 2FA / WAF detection
    logged_in_indicators: tuple[str, ...] = ()
    balance_display: tuple[str, ...] = ()
    logged_out_indicators: tuple[str, ...] = ()
    guest_text_markers: tuple[str, ...] = ()
    two_fa_selectors: tuple[str, ...] = _TWO_FA_SELECTORS
    extra_captcha_selectors: tuple[str, ...] = ()
    extra_waf_selectors: tuple[str, ...] = ()

    # Match page selection & market containers
    selection_candidates: tuple[str, ...] = ()
    selection_label_subselectors: tuple[str, ...] = ()
    selection_odds_subselectors: tuple[str, ...] = ()
    market_container_selectors: tuple[str, ...] = ()
    market_heading_subselectors: tuple[str, ...] = ()

    # Betslip structure, stake, payout, cap banner, submit
    betslip_wrapper: tuple[str, ...] = ()
    betslip_leg: tuple[str, ...] = ()
    betslip_selection_id: tuple[str, ...] = ()
    betslip_match: tuple[str, ...] = ()
    betslip_selection: tuple[str, ...] = ()
    betslip_odds: tuple[str, ...] = ()
    betslip_suspended: tuple[str, ...] = ()
    betslip_empty_markers: tuple[str, ...] = ()
    betslip_empty_texts: tuple[str, ...] = ()
    betslip_count: tuple[str, ...] = ()
    betslip_remove_marker: tuple[str, ...] = ()
    betslip_clear_button: tuple[str, ...] = ()
    betslip_stake_input: tuple[str, ...] = ()
    betslip_payout: tuple[str, ...] = ()
    stake_cap_banner: tuple[str, ...] = ()
    submit_button: tuple[str, ...] = ()
    require_empty_marker_before_pick: bool = False

    # Post-submit receipt & explicit rejection banners
    ticket_receipt: tuple[str, ...] = ()
    submit_error_banner: tuple[str, ...] = ()
    submit_reject_patterns: tuple[str, ...] = _DEFAULT_SUBMIT_REJECT_PATTERNS

    # Open tickets ("Moje tikety"), storno trigger, confirmation modal, rejection
    open_tickets_nav: tuple[str, ...] = ()
    open_ticket_row: tuple[str, ...] = ()
    storno_button: tuple[str, ...] = ()
    storno_confirm_button: tuple[str, ...] = ()
    storno_countdown: tuple[str, ...] = ()
    storno_error_banner: tuple[str, ...] = ()
    storno_reject_patterns: tuple[str, ...] = _DEFAULT_STORNO_REJECT_PATTERNS

    # Ledger / transactions view for independent proof #2
    ledger_nav: tuple[str, ...] = ()
    ledger_credit_row: tuple[str, ...] = ()

    # Unsafe controls forbidden during selection picking / betslip clearing
    unsafe_action_selectors: tuple[str, ...] = ()

    # Per-selector-group provenance ("verified_live_r21" | "verified_r18" | "provisional_unobserved_authenticated")
    selector_provenance: Mapping[str, str] = field(default_factory=lambda: _EMPTY_META)


# ---------------------------------------------------------------------------
# Typed Immutable Result Dataclasses
# ---------------------------------------------------------------------------


def _freeze_meta(meta: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    if not meta:
        return _EMPTY_META
    return MappingProxyType({str(k): v for k, v in meta.items()})


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class SessionHealthResult:
    """Result of ``BaseBrowserExecutionAdapter.check_session_health``.

    Aligned 1:1 with ``AG-PILOT-CORE``, ``AG-UI-SESSIONS``, and ``check-session`` CLI.
    A fresh EUR observation may feed manual account sync, never storno dual-proof.
    """

    bookmaker: str
    status: SessionHealthStatus
    logged_in: bool
    healthy: bool
    needs_attention: bool = False
    attention_reason: Optional[str] = None
    balance_minor: Optional[int] = None
    balance_text: Optional[str] = None
    currency: str = "EUR"
    checked_at: float = 0.0
    gate: AccessGateKind = AccessGateKind.NONE
    anomaly_code: AnomalyCode = AnomalyCode.NONE
    profile_exists: Optional[bool] = None
    perms_ok: Optional[bool] = None
    detail: str = ""
    page_url: str = ""
    audit_step_seq: Optional[int] = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)

    def __post_init__(self) -> None:
        if type(self.healthy) is not bool:
            raise TypeError("SessionHealthResult.healthy must be a bool")
        if type(self.logged_in) is not bool:
            raise TypeError("SessionHealthResult.logged_in must be a bool")
        if type(self.needs_attention) is not bool:
            raise TypeError("SessionHealthResult.needs_attention must be a bool")
        if not isinstance(self.status, SessionHealthStatus):
            raise TypeError("SessionHealthResult.status must be a SessionHealthStatus")
        if not isinstance(self.gate, AccessGateKind):
            raise TypeError("SessionHealthResult.gate must be an AccessGateKind")
        if not isinstance(self.anomaly_code, AnomalyCode):
            raise TypeError("SessionHealthResult.anomaly_code must be an AnomalyCode")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if self.healthy:
            if self.status != SessionHealthStatus.LOGGED_IN or not self.logged_in or self.needs_attention:
                raise ValueError(
                    "SessionHealthResult.healthy=True requires status=logged_in, logged_in=True, needs_attention=False"
                )
        if self.balance_minor is not None:
            if isinstance(self.balance_minor, bool) or not isinstance(self.balance_minor, int) or self.balance_minor < 0:
                raise ValueError("SessionHealthResult.balance_minor must be a non-negative int or None")
        object.__setattr__(self, "page_url", sanitize_text(self.page_url))
        object.__setattr__(self, "detail", sanitize_text(self.detail))
        if self.attention_reason is not None:
            object.__setattr__(self, "attention_reason", sanitize_text(self.attention_reason))
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))

    @property
    def balance_cents(self) -> Optional[int]:
        return self.balance_minor

    @property
    def balance_eur(self) -> Optional[Decimal]:
        return None if self.balance_minor is None else cents_to_decimal_eur(self.balance_minor)

    @property
    def balance_display(self) -> Optional[str]:
        if self.balance_minor is None:
            return None
        return f"{cents_to_decimal_eur(self.balance_minor):.2f} {self.currency}"

    @property
    def observed_at(self) -> float:
        return self.checked_at

    @property
    def gate_kind(self) -> AccessGateKind:
        return self.gate

    @property
    def reason(self) -> str:
        return self.detail

    @property
    def ui_status(self) -> str:
        return self.status.value

    def to_dict(self) -> dict[str, Any]:
        return sanitize_payload(
            {
                "ok": self.healthy,
                "bookmaker": self.bookmaker,
                "healthy": self.healthy,
                "status": self.status.value,
                "logged_in": self.logged_in,
                "needs_attention": self.needs_attention,
                "attention_reason": self.attention_reason,
                "balance_minor": self.balance_minor,
                "balance_cents": self.balance_minor,
                "balance_eur": f"{self.balance_eur:.2f}" if self.balance_eur is not None else None,
                "balance_display": self.balance_display,
                "balance_note": "display_only_never_for_settlement_or_storno_proof",
                "currency": self.currency,
                "checked_at": self.checked_at,
                "last_checked_at": _utc_iso(self.checked_at) if self.checked_at > 0 else None,
                "gate": self.gate.value,
                "gate_kind": self.gate.value,
                "anomaly_code": self.anomaly_code.value,
                "profile_exists": self.profile_exists,
                "perms_ok": self.perms_ok,
                "detail": self.detail,
                "reason": self.detail,
                "page_url": self.page_url,
                "audit_step_seq": self.audit_step_seq,
                "metadata": dict(self.metadata),
            }
        )


@dataclass(frozen=True)
class PrepareLegResult:
    """Result of ``BaseBrowserExecutionAdapter.prepare_leg`` (passed into ``submit_leg``)."""

    ready: bool
    status: AdapterPrepareStatus
    bookmaker: str
    match_url: str
    market: str
    selection: str
    stake_eur: int
    min_acceptable_odds: Decimal
    prepared_at: float
    observed_odds: Optional[Decimal] = None
    potential_payout_cents: Optional[int] = None
    max_stake_cents: Optional[int] = None
    selection_id: Optional[str] = None
    market_id: Optional[str] = None
    submit_selector: Optional[str] = None
    submit_xy: Optional[tuple[int, int]] = None
    betslip_verified: bool = False
    selection_open: Optional[bool] = None
    prepare_token: Optional[str] = None
    session_health: Optional[SessionHealthResult] = None
    stake_cap_banner: Optional[StakeCapBanner] = None
    anomaly_code: AnomalyCode = AnomalyCode.NONE
    reason: str = ""
    audit_step_seq: Optional[int] = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)
    # Only the cached browser result retains the proof. Metadata crosses the broker boundary.
    _leg_identity: Optional[_LegIdentity] = field(default=None, repr=False, compare=False)
    _leg_mark: Optional["_LegMark"] = field(default=None, repr=False, compare=False)
    storno_available: Optional[bool] = None
    storno_deadline_at: Optional[float] = None
    _dry_run_only: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.ready) is not bool:
            raise TypeError("PrepareLegResult.ready must be a bool")
        if self.storno_available is not None and type(self.storno_available) is not bool:
            raise TypeError("storno_available must be bool or None")
        if not isinstance(self.status, AdapterPrepareStatus):
            raise TypeError("PrepareLegResult.status must be an AdapterPrepareStatus")
        if not isinstance(self.anomaly_code, AnomalyCode):
            raise TypeError("PrepareLegResult.anomaly_code must be an AnomalyCode")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "match_url", sanitize_text(self.match_url))
        if isinstance(self.stake_eur, bool) or not isinstance(self.stake_eur, int):
            raise TypeError("PrepareLegResult.stake_eur must be an int")
        if self.observed_odds is not None:
            object.__setattr__(self, "observed_odds", coerce_exact_odds(self.observed_odds, "observed_odds"))
        if self.selection_open is None:
            derived_open = self.status in (
                AdapterPrepareStatus.READY,
                AdapterPrepareStatus.ODDS_DROPPED,
                AdapterPrepareStatus.STAKE_CAPPED,
            )
            object.__setattr__(self, "selection_open", derived_open)
        elif type(self.selection_open) is not bool:
            raise TypeError("PrepareLegResult.selection_open must be a bool or None")
        if self.ready:
            if self.status != AdapterPrepareStatus.READY:
                raise ValueError("PrepareLegResult.ready=True requires status=READY")
            if self.stake_eur <= 0:
                raise ValueError("PrepareLegResult.ready=True requires stake_eur > 0")
            if self.observed_odds is None:
                raise ValueError("PrepareLegResult.ready=True requires observed_odds")
            if self.observed_odds < self.min_acceptable_odds:
                raise ValueError("PrepareLegResult.ready=True requires observed_odds >= min_acceptable_odds")
            if not self.betslip_verified:
                raise ValueError("PrepareLegResult.ready=True requires betslip_verified=True")
            if not self.selection_open:
                raise ValueError("PrepareLegResult.ready=True requires selection_open=True")
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))

    @property
    def stake_cents(self) -> int:
        return self.stake_eur * 100

    @property
    def observed_at(self) -> float:
        return self.prepared_at

    def to_core_result(self) -> CorePrepareLegResult:
        """Bridge cleanly to ``surebet.execution.adapter.PrepareLegResult``."""
        rule = get_storno_rule(self.bookmaker)
        meta = dict(self.metadata)
        meta["adapter_prepare_status"] = self.status.value
        meta["anomaly_code"] = self.anomaly_code.value
        if self.status == AdapterPrepareStatus.READY and self.ready and self.observed_odds is not None:
            return CorePrepareLegResult(
                status=PrepareStatus.READY,
                bookmaker=self.bookmaker,
                observed_at=self.prepared_at,
                live_odds=self.observed_odds,
                max_stake_cents=self.max_stake_cents,
                selection_open=True,
                storno_available=rule.is_verified_online_cancellable,
                prepare_token=self.prepare_token,
                reason=self.reason or "ok",
                metadata=meta,
            )
        if self.status == AdapterPrepareStatus.ODDS_DROPPED and self.observed_odds is not None:
            return CorePrepareLegResult(
                status=PrepareStatus.ODDS_SHIFTED,
                bookmaker=self.bookmaker,
                observed_at=self.prepared_at,
                live_odds=self.observed_odds,
                max_stake_cents=self.max_stake_cents,
                selection_open=True,
                storno_available=rule.is_verified_online_cancellable,
                reason=self.reason or "odds_dropped",
                metadata=meta,
            )
        if (
            self.status == AdapterPrepareStatus.STAKE_CAPPED
            and self.observed_odds is not None
            and self.max_stake_cents is not None
        ):
            return CorePrepareLegResult(
                status=PrepareStatus.CAPPED,
                bookmaker=self.bookmaker,
                observed_at=self.prepared_at,
                live_odds=self.observed_odds,
                max_stake_cents=self.max_stake_cents,
                selection_open=True,
                storno_available=rule.is_verified_online_cancellable,
                reason=self.reason or "stake_capped",
                metadata=meta,
            )
        if self.status in (
            AdapterPrepareStatus.SELECTION_NOT_FOUND,
            AdapterPrepareStatus.SELECTION_SUSPENDED,
            AdapterPrepareStatus.INVALID_STAKE,
            AdapterPrepareStatus.INSUFFICIENT_BALANCE,
            AdapterPrepareStatus.STAKE_CAPPED,
        ):
            return CorePrepareLegResult(
                status=PrepareStatus.REJECTED,
                bookmaker=self.bookmaker,
                observed_at=self.prepared_at,
                live_odds=self.observed_odds,
                max_stake_cents=self.max_stake_cents,
                selection_open=bool(self.selection_open),
                storno_available=rule.is_verified_online_cancellable,
                reason=self.reason or self.status.value.lower(),
                metadata=meta,
            )
        return CorePrepareLegResult(
            status=PrepareStatus.UNCERTAIN,
            bookmaker=self.bookmaker,
            observed_at=self.prepared_at,
            live_odds=self.observed_odds,
            max_stake_cents=self.max_stake_cents,
            selection_open=False,
            storno_available=rule.is_verified_online_cancellable,
            reason=self.reason or self.status.value.lower(),
            metadata=meta,
        )


@dataclass(frozen=True)
class SubmitLegResult:
    """Result of ``BaseBrowserExecutionAdapter.submit_leg``."""

    status: AdapterSubmitStatus
    bookmaker: str
    dry_run: bool
    observed_at: float
    ticket_id: Optional[str] = None
    accepted_stake_cents: Optional[int] = None
    accepted_odds: Optional[Decimal] = None
    observed_odds: Optional[Decimal] = None
    accepted_at: Optional[float] = None
    storno_window_seconds: Optional[int] = None
    storno_deadline_at: Optional[float] = None
    submit_selector: Optional[str] = None
    submit_xy: Optional[tuple[int, int]] = None
    anomaly_code: AnomalyCode = AnomalyCode.NONE
    reason: str = ""
    session_health: Optional[SessionHealthResult] = None
    audit_step_seq: Optional[int] = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)
    fixture: Optional[str] = None
    market_id: Optional[str] = None
    selection_id: Optional[str] = None
    outcome: Optional[str] = None
    intent_id: Optional[str] = None
    storno_activated: Optional[bool] = None
    # Complete native response set. Never take this from RPC, preparation or a DOM flag.
    provider_receipts: object = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.status, AdapterSubmitStatus):
            raise TypeError("SubmitLegResult.status must be an AdapterSubmitStatus")
        if type(self.dry_run) is not bool:
            raise TypeError("SubmitLegResult.dry_run must be a bool")
        if not isinstance(self.anomaly_code, AnomalyCode):
            raise TypeError("SubmitLegResult.anomaly_code must be an AnomalyCode")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if self.ticket_id is not None:
            if not isinstance(self.ticket_id, str):
                raise TypeError("SubmitLegResult.ticket_id must be a str or None")
            stripped_tid = self.ticket_id.strip()
            object.__setattr__(self, "ticket_id", stripped_tid or None)
        if self.accepted_odds is not None:
            object.__setattr__(self, "accepted_odds", coerce_exact_odds(self.accepted_odds, "accepted_odds"))
        if self.observed_odds is not None:
            object.__setattr__(self, "observed_odds", coerce_exact_odds(self.observed_odds, "observed_odds"))
        if self.status in (AdapterSubmitStatus.ACCEPTED, AdapterSubmitStatus.CAPPED):
            if self.dry_run:
                raise ValueError("dry_run=True cannot produce ACCEPTED/CAPPED SubmitLegResult")
            if not self.ticket_id or self.accepted_stake_cents is None or self.accepted_odds is None:
                raise ValueError(
                    f"SubmitLegResult.{self.status.value} requires ticket_id, accepted_stake_cents, accepted_odds"
                )
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))

    @property
    def accepted_cents(self) -> Optional[int]:
        return self.accepted_stake_cents

    @property
    def accepted_stake_eur(self) -> Optional[Decimal]:
        return None if self.accepted_stake_cents is None else cents_to_decimal_eur(self.accepted_stake_cents)

    def to_core_result(self) -> CoreSubmitLegResult:
        """Bridge cleanly to ``surebet.execution.adapter.SubmitLegResult``."""
        meta = dict(self.metadata)
        meta["adapter_submit_status"] = self.status.value
        meta["anomaly_code"] = self.anomaly_code.value
        meta["dry_run"] = self.dry_run
        if self.status in (AdapterSubmitStatus.ACCEPTED, AdapterSubmitStatus.CAPPED) and self.accepted_at is None:
            return CoreSubmitLegResult(status=SubmitStatus.UNCERTAIN, bookmaker=self.bookmaker,
                                       observed_at=self.observed_at, reason="receipt_time_invalid")
        if self.status == AdapterSubmitStatus.ACCEPTED:
            return CoreSubmitLegResult(
                status=SubmitStatus.ACCEPTED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                accepted_cents=self.accepted_stake_cents,
                accepted_odds=self.accepted_odds,
                accepted_at=self.accepted_at,
                storno_activated=self.storno_activated,
                ticket_storno_deadline_at=self.storno_deadline_at,
                reason=self.reason or "accepted",
                metadata=meta,
            )
        if self.status == AdapterSubmitStatus.CAPPED:
            return CoreSubmitLegResult(
                status=SubmitStatus.CAPPED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                accepted_cents=self.accepted_stake_cents,
                accepted_odds=self.accepted_odds,
                accepted_at=self.accepted_at,
                storno_activated=self.storno_activated,
                ticket_storno_deadline_at=self.storno_deadline_at,
                reason=self.reason or "capped",
                metadata=meta,
            )
        # This conversion has no request to bind a provider refusal against.
        # Only a local stop before pressing can be classified as a clean refusal.
        if self.status in (AdapterSubmitStatus.ABORTED, AdapterSubmitStatus.DRY_RUN_HALT):
            return CoreSubmitLegResult(
                status=SubmitStatus.REJECTED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                reason=self.reason or self.status.value.lower(),
                metadata=meta,
            )
        return CoreSubmitLegResult(
            status=SubmitStatus.UNCERTAIN,
            bookmaker=self.bookmaker,
            observed_at=self.observed_at,
            ticket_id=self.ticket_id,
            reason=self.reason or "uncertain",
            metadata=meta,
        )


@dataclass(frozen=True)
class StornoResult:
    """Result of ``BaseBrowserExecutionAdapter.cancel_leg_online`` with strict dual-proof evidence."""

    status: StornoStatus
    bookmaker: str
    ticket_id: str
    dry_run: bool
    verified: bool
    observed_at: float
    storno_window_seconds: Optional[int] = None
    ticket_id_cancelled_proof: Optional[TicketIdCancelledProof] = None
    ledger_credit_proof: Optional[LedgerCreditProof] = None
    dual_proof: Optional[DualProofCancellationEvidence] = None
    balance_delta_only: bool = False
    balance_delta_cents: Optional[int] = None
    storno_selector: Optional[str] = None
    storno_xy: Optional[tuple[int, int]] = None
    anomaly_code: AnomalyCode = AnomalyCode.NONE
    reason: str = ""
    session_health: Optional[SessionHealthResult] = None
    audit_step_seq: Optional[int] = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)

    def __post_init__(self) -> None:
        if not isinstance(self.status, StornoStatus):
            raise TypeError("StornoResult.status must be a StornoStatus")
        if type(self.dry_run) is not bool:
            raise TypeError("StornoResult.dry_run must be a bool")
        if type(self.verified) is not bool:
            raise TypeError("StornoResult.verified must be a bool")
        if not isinstance(self.anomaly_code, AnomalyCode):
            raise TypeError("StornoResult.anomaly_code must be an AnomalyCode")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if self.status == StornoStatus.CANCELLED and (
            self.dry_run or self.verified or self.ticket_id_cancelled_proof is None
            or self.ledger_credit_proof is not None or self.dual_proof is None
            or self.dual_proof.has_ledger_refund or not self.dual_proof.has_cancellation_proof
        ):
            raise ValueError("refund_unbound")
        if self.status == StornoStatus.STORNO_CONFIRMED:
            if self.dry_run:
                raise ValueError("dry_run=True cannot produce STORNO_CONFIRMED")
            if not self.verified:
                raise ValueError("STORNO_CONFIRMED requires verified=True")
            if self.ticket_id_cancelled_proof is None or self.ledger_credit_proof is None or self.dual_proof is None:
                raise ValueError("STORNO_CONFIRMED requires both ticket_id_cancelled_proof and ledger_credit_proof")
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))

    def to_core_result(self) -> CancelTicketResult:
        """Bridge cleanly to ``surebet.execution.adapter.CancelTicketResult``."""
        meta = dict(self.metadata)
        meta["adapter_storno_status"] = self.status.value
        meta["anomaly_code"] = self.anomaly_code.value
        meta["dry_run"] = self.dry_run
        meta["balance_delta_only"] = self.balance_delta_only
        ev = self.dual_proof if self.dual_proof is not None else DualProofCancellationEvidence()
        if self.status == StornoStatus.CANCELLED or (self.status == StornoStatus.STORNO_CONFIRMED and self.verified):
            return CancelTicketResult(
                status=CancelStatus.CANCELLED,
                bookmaker=self.bookmaker,
                ticket_id=self.ticket_id,
                observed_at=self.observed_at,
                evidence=ev,
                reason=self.reason or "storno_confirmed",
                metadata=meta,
            )
        if self.status in (StornoStatus.UNCERTAIN, StornoStatus.STORNO_UNVERIFIED):
            return CancelTicketResult(
                status=CancelStatus.UNCERTAIN,
                bookmaker=self.bookmaker,
                ticket_id=self.ticket_id,
                observed_at=self.observed_at,
                evidence=ev,
                reason=self.reason or self.status.value.lower(),
                metadata=meta,
            )
        if self.anomaly_code == AnomalyCode.STORNO_WINDOW_EXPIRED or "window_expired" in self.reason:
            core_status = CancelStatus.REJECTED_WINDOW_EXPIRED
        elif "unavailable" in self.reason or "disabled" in self.reason or "not_found" in self.reason:
            core_status = CancelStatus.REJECTED_UNAVAILABLE
        else:
            core_status = CancelStatus.REJECTED
        return CancelTicketResult(
            status=core_status,
            bookmaker=self.bookmaker,
            ticket_id=self.ticket_id,
            observed_at=self.observed_at,
            evidence=ev,
            reason=self.reason or self.status.value.lower(),
            metadata=meta,
        )


@dataclass(frozen=True)
class TicketQueryResult:
    """Result of strictly read-only ``BaseBrowserExecutionAdapter.query_ticket_status``."""

    status: TicketStatus
    bookmaker: str
    ticket_id: str
    observed_at: float
    accepted_stake_cents: Optional[int] = None
    accepted_odds: Optional[Decimal] = None
    accepted_at: Optional[float] = None
    ticket_id_cancelled_proof: Optional[TicketIdCancelledProof] = None
    ledger_credit_proof: Optional[LedgerCreditProof] = None
    dual_proof: Optional[DualProofCancellationEvidence] = None
    dual_proof_confirmed: bool = False
    balance_delta_only: bool = False
    balance_delta_cents: Optional[int] = None
    anomaly_code: AnomalyCode = AnomalyCode.NONE
    reason: str = ""
    session_health: Optional[SessionHealthResult] = None
    audit_step_seq: Optional[int] = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)
    provider_proof: Optional[ProviderOutcomeProof] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.status, TicketStatus):
            raise TypeError("TicketQueryResult.status must be a TicketStatus")
        if not isinstance(self.anomaly_code, AnomalyCode):
            raise TypeError("TicketQueryResult.anomaly_code must be an AnomalyCode")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if isinstance(self.ticket_id, str):
            object.__setattr__(self, "ticket_id", self.ticket_id.strip())
        if self.accepted_odds is not None:
            object.__setattr__(self, "accepted_odds", coerce_exact_odds(self.accepted_odds, "accepted_odds"))
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))

    @property
    def accepted_cents(self) -> Optional[int]:
        return self.accepted_stake_cents

    def to_core_result(self) -> TicketStatusResult:
        meta = dict(self.metadata)
        meta["anomaly_code"] = self.anomaly_code.value
        meta["dual_proof_confirmed"] = self.dual_proof_confirmed
        meta["balance_delta_only"] = self.balance_delta_only
        eff_tid = self.ticket_id or None
        provider_proof: Optional[ProviderOutcomeProof] = None
        if self.status in (TicketStatus.CONFIRMED, TicketStatus.CAPPED, TicketStatus.REJECTED) and (
                self.anomaly_code == AnomalyCode.NONE and not self.balance_delta_only):
            provider_proof = self.provider_proof
        if self.status in (TicketStatus.CONFIRMED, TicketStatus.CAPPED):
            if eff_tid and self.accepted_stake_cents and self.accepted_odds is not None and self.accepted_at is not None:
                return TicketStatusResult(
                    status=self.status,
                    bookmaker=self.bookmaker,
                    observed_at=self.observed_at,
                    ticket_id=eff_tid,
                    accepted_cents=self.accepted_stake_cents,
                    accepted_odds=self.accepted_odds,
                    accepted_at=self.accepted_at,
                    provider_proof=provider_proof,
                    dual_proof=self.dual_proof,
                    reason=self.reason or self.status.value.lower(),
                    metadata=meta,
                )
            return TicketStatusResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=eff_tid,
                provider_proof=provider_proof,
                dual_proof=self.dual_proof,
                reason="confirmed_ticket_missing_required_fields",
                metadata=meta,
            )
        return TicketStatusResult(
            status=self.status,
            bookmaker=self.bookmaker,
            observed_at=self.observed_at,
            ticket_id=eff_tid,
            accepted_cents=self.accepted_stake_cents if (self.accepted_stake_cents and self.accepted_stake_cents > 0) else None,
            accepted_odds=self.accepted_odds,
            accepted_at=self.accepted_at,
            provider_proof=provider_proof,
            dual_proof=self.dual_proof,
            reason=self.reason or self.status.value.lower(),
            metadata=meta,
        )


# ---------------------------------------------------------------------------
# Pure helper utilities
# ---------------------------------------------------------------------------


_SUBMIT_AMOUNT_RE = re.compile(r"stavi[tť] ((?:\d+|[1-9]\d{0,2}(?: \d{3})+)(?:[.,]\d{1,2})? ?(?:€|eur))", re.IGNORECASE)


def _norm_text(value: Optional[str]) -> str:
    if not isinstance(value, str):
        return ""
    s = value.replace("\u00a0", " ").replace("−", "-")
    return re.sub(r"\s+", " ", s).strip()


def _norm_ci(value: Optional[str]) -> str:
    return _norm_text(value).casefold()


def _clean_ticket_id(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = re.sub(
        r"^(?:ticket|tiket|číslo\s+tiketu|cislo\s+tiketu|id|#)\s*[:#]?\s*",
        "",
        raw.strip(),
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or None


def _refund_ticket_id(raw: Any, bookmaker: str) -> Optional[str]:
    if not uses_pilot_refund_contract(bookmaker):
        return _clean_ticket_id(raw) if isinstance(raw, str) else None
    # Provider identifiers are opaque, including leading "id", "ticket" and "#".
    return raw if type(raw) is str and raw and raw == raw.strip() else None


def _check_refund_times(bookmaker: str, *times: Any) -> None:
    if uses_pilot_refund_contract(bookmaker):
        for value in times:
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
                raise ValueError("refund_time_invalid")


def _contains_exact_ticket_id(text: Optional[str], ticket_id: str) -> bool:
    if not text or not ticket_id:
        return False
    pattern = r"(?<![A-Za-z0-9_-])" + re.escape(ticket_id) + r"(?![A-Za-z0-9_-])"
    return re.search(pattern, text) is not None


def _parse_int_attr(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    s = value.strip()
    if not s or not re.fullmatch(r"-?[0-9]+", s):
        return None
    return int(s)


def _parse_float_attr(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        val = float(value.strip())
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _first_element_text(container: BrowserElement | BrowserDriver, selectors: Sequence[str]) -> Optional[str]:
    for sel in selectors:
        els = container.query_all(sel)
        if not els:
            continue
        txt = _norm_text(els[0].inner_text())
        if txt:
            return txt
    return None


def _extract_odds_from_text(text: str) -> Optional[Decimal]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for line in reversed(lines):
        if re.fullmatch(r"@?\s*[0-9]+[.,][0-9]{1,4}", line):
            dec = parse_odds_decimal(line)
            if dec is not None:
                return dec
    for line in reversed(lines):
        dec = parse_odds_decimal(line)
        if dec is not None:
            return dec
    return None


_UNJOINABLE_CSS_PSEUDO_RE = re.compile(
    r":(?:has-text|text|text-is|visible|nth-match)\s*\(|:visible\b",
    re.IGNORECASE,
)

_STAKE_FIELD_BASE_ATTRS: tuple[str, ...] = (
    "data-harness-trap",
    "data-unsafe-action",
    "readonly",
    "type",
    "autocomplete",
    "id",
    "name",
    "aria-label",
    "placeholder",
    "title",
    "data-test",
    "data-atid",
)

_SENSITIVE_FIELD_RE = re.compile(
    r"otp|password|passwd|passcode|sms.?code|one.?time|verification|security.?code|"
    r"2fa|mfa|(?<!\bs)pin\b|cvv|cvc|heslo|overovací",
    re.IGNORECASE,
)

_CDP_STAKE_FIELD_SNAPSHOT_JS = (
    "function(names){"
    "const attrs={};"
    "for(const k of names){attrs[k]=this.hasAttribute(k)?this.getAttribute(k):null;}"
    "return {"
    "attrs,"
    "inner_text:this.innerText??this.textContent??'',"
    "tag_name:this.tagName||'',"
    "role:this.hasAttribute('role')?this.getAttribute('role'):null,"
    "disabled:this.hasAttribute('disabled')?this.getAttribute('disabled'):null,"
    "class_name:typeof this.className==='string'?this.className:''"
    "};"
    "}"
)

_SESSION_BALANCE_ROWS_JS = r"""
    const balanceRows = selectors => {
        const ids = new Map(), hits = [];
        for (const sel of selectors) {
            const nodes = document.querySelectorAll(sel);
            if (nodes.length > LIMIT) return [];
            for (const el of nodes) {
                if (!isVis(el)) continue;
                if (!el.isConnected || hits.length >= LIMIT) return [];
                if (!ids.has(el)) ids.set(el, ids.size);
                hits.push([sel, el]);
            }
        }
        const rows = [];
        for (const [sel, el] of hits) {
            const evidence = [], children = [];
            for (let p = el; p; p = p.parentElement) {
                if (evidence.length >= LIMIT || UNBOUND.some(k => p.hasAttribute(k))) return [];
                evidence.push(Object.fromEntries(ATTRS.map(k => [k, p.getAttribute(k)])));
            }
            for (const [child, id] of ids) {
                if (child !== el && el.contains(child)) children.push(id);
            }
            let text = el.innerText;
            if (children.length && sel === '#user-box-view') {
                const names = el.querySelectorAll('#user-box .username');
                if (names.length === 1 && isVis(names[0])) {
                    const name = names[0].innerText;
                    if (/^[A-Za-z_]{1,48}$/.test(name) && text.startsWith(name))
                        text = text.slice(name.length).replace(/^[ \r\n]+/, '');
                }
            }
            rows.push([sel, text, evidence, ids.get(el), children]);
        }
        return rows;
    };
""".replace("ATTRS", json.dumps(BALANCE_ATTRIBUTES)).replace(
    "UNBOUND", json.dumps(UNBOUND_ATTRIBUTES)).replace("LIMIT", str(MAX_SESSION_NODES))

_CDP_TICKET_VISIBILITY = (
    "const isVis=el=>{"
    "if(!el||el.hasAttribute('hidden'))return false;"
    "const cs=getComputedStyle(el);"
    "if(cs.display==='none'||cs.visibility==='hidden'||cs.visibility==='collapse'||cs.opacity==='0')return false;"
    "const r=el.getBoundingClientRect();"
    "return Boolean(r&&r.width>0&&r.height>0);};"
)


def _ticket_visible(el: BrowserElement) -> bool:
    # Avoid serializing hundreds of CSS properties on every slip re-read.
    if type(el) is ActiveCdpElement:
        return el._call_on_remote("function(){" + _CDP_TICKET_VISIBILITY + "return this.isConnected && isVis(this)}") is True
    return el.is_visible()


_CDP_BETSLIP_LEG_INFO_JS = (
    "function(arg){"
    "const safeQsa=(root,sel)=>{try{return Array.from(root.querySelectorAll(sel));}catch(e){return [];}};"
    "const norm=s=>(typeof s==='string'?s:'').replace(/\\u00a0/g,' ').replace(/\\u2212/g,'-').replace(/\\s+/g,' ').trim();"
    "const txtOf=el=>(el?(el.innerText??el.textContent??''):'');"
    "const firstText=(root,sels)=>{"
    "for(const sel of sels){"
    "const els=safeQsa(root,sel);"
    "if(!els.length)continue;"
    "const t=norm(txtOf(els[0]));"
    "if(t)return t;"
    "}return '';};"
    + _CDP_TICKET_VISIBILITY +
    "const attr=k=>(this.hasAttribute(k)?this.getAttribute(k):null);"
    "const raw_text=txtOf(this);"
    "let sel_id=attr('data-selection-id');"
    "let conflicting=false;"
    "for(const sel of arg.sel_id_sels){"
    "const children=safeQsa(this,sel);"
    "if(!children.length)continue;"
    "const child_id=children[0].hasAttribute('data-selection-id')?children[0].getAttribute('data-selection-id'):null;"
    "conflicting=children.length!==1||!child_id||(sel_id!==null&&child_id!==sel_id);"
    "sel_id=child_id;"
    "break;}"
    "const match_text=firstText(this,arg.match_sels);"
    "const selection_text=firstText(this,arg.selection_sels);"
    "const raw_odds_text=firstText(this,arg.odds_sels);"
    "let suspended=false;"
    "for(const sel of arg.suspended_sels){"
    "const els=safeQsa(this,sel);"
    "if(els.some(isVis)){suspended=true;break;}}"
    "return {"
    "raw_text,"
    "data_selection_id:sel_id,"
    "identity_conflict:conflicting,"
    "match_text,"
    "selection_text,"
    "raw_odds_text,"
    "data_odds:attr('data-odds'),"
    "suspended,"
    "data_suspended:attr('data-suspended')"
    "};"
    "}"
)

_CDP_CLICK_TARGET_PRECHECK_JS = (
    "function(){"
    "if(!this||!this.isConnected)return {visible:false,enabled:false,in_viewport:false,x:0,y:0,width:0,height:0};"
    "const hidden=this.hasAttribute('hidden');"
    "const win=(this.ownerDocument&&this.ownerDocument.defaultView)||window;"
    "const cs=win.getComputedStyle(this);"
    "const r=this.getBoundingClientRect();"
    "const width=r?Number(r.width):0;"
    "const height=r?Number(r.height):0;"
    "const x=r?Number(r.left):0;"
    "const y=r?Number(r.top):0;"
    "const finite=Number.isFinite(x)&&Number.isFinite(y)&&Number.isFinite(width)&&Number.isFinite(height);"
    "const styleOk=!hidden&&cs.display!=='none'&&cs.visibility!=='hidden'&&cs.visibility!=='collapse'&&cs.opacity!=='0';"
    "const visible=Boolean(styleOk&&finite&&width>0&&height>0);"
    "const ariaDis=this.getAttribute('aria-disabled');"
    "const enabled=!this.hasAttribute('disabled')&&!(ariaDis!==null&&ariaDis.trim().toLowerCase()==='true');"
    "const vw=win.innerWidth||0;"
    "const vh=win.innerHeight||0;"
    "const in_viewport=Boolean(visible&&x>=0&&y>=0&&x+width<=vw&&y+height<=vh);"
    "return {visible,enabled,in_viewport,x,y,width,height};"
    "}"
)

_CDP_STEP7_SNAPSHOT_JS = (
    "function(arg){"
    "const safeQsa=(root,sel)=>{try{return Array.from(root.querySelectorAll(sel));}catch(e){return [];}};"
    "const isVis=el=>{"
    "if(!el||!el.isConnected||el.hasAttribute('hidden'))return false;"
    "const win=(el.ownerDocument&&el.ownerDocument.defaultView)||window;"
    "const cs=win.getComputedStyle(el);"
    "if(cs.display==='none'||cs.visibility==='hidden'||cs.visibility==='collapse'||cs.opacity==='0')return false;"
    "const r=el.getBoundingClientRect();"
    "return Boolean(r&&r.width>0&&r.height>0);};"
    "const findWrapper=(self,sels)=>{"
    "const doc=self.ownerDocument||document;"
    "const seen=new Set();"
    "const containing=[];"
    "const allVis=[];"
    "for(const sel of sels){"
    "for(const el of safeQsa(doc,sel)){"
    "if(seen.has(el))continue;seen.add(el);"
    "if(!isVis(el))continue;"
    "allVis.push(el);"
    "if(el.contains(self))containing.push(el);}}"
    "if(containing.length===1)return containing[0];"
    "if(containing.length>1)return null;"
    "if(allVis.length===1)return allVis[0];"
    "return null;};"
    "const legSig=root=>{"
    "const idAttrs=['id','data-event-id','data-market-id','data-selection-id','data-odds','data-suspended'];"
    "const parts=idAttrs.map(k=>root.hasAttribute(k)?`${k}=${root.getAttribute(k)}`:`${k}=`);"
    "for(const k of idAttrs){"
    "for(const c of safeQsa(root,`[${k}]`))parts.push(`c:${k}=${c.getAttribute(k)}`);}"
    "return parts.join(';');};"
    "const wrapper=findWrapper(this,arg.wrapper_sels||[]);"
    "if(!wrapper)return null;"
    "let leg_count=0;let leg_sel='';let leg_el=null;"
    "for(const sel of (arg.leg_sels||[])){"
    "const els=safeQsa(wrapper,sel).filter(isVis);"
    "if(els.length){leg_count=els.length;leg_sel=sel;leg_el=els[0];break;}}"
    "if(leg_count!==1||!leg_el)return null;"
    "const wrapper_text=String(wrapper.innerText??wrapper.textContent??'');"
    "if(!wrapper_text)return null;"
    "return {wrapper_text,leg_sel,leg_count,leg_sig:legSig(leg_el),attr_names:arg.attr_names||[]};"
    "}"
)

_CDP_STEP7_FINAL_VERIFY_JS = (
    "function(arg){"
    "const safeQsa=(root,sel)=>{try{return Array.from(root.querySelectorAll(sel));}catch(e){return [];}};"
    "const isVis=el=>{"
    "if(!el||!el.isConnected||el.hasAttribute('hidden'))return false;"
    "const win=(el.ownerDocument&&el.ownerDocument.defaultView)||window;"
    "const cs=win.getComputedStyle(el);"
    "if(cs.display==='none'||cs.visibility==='hidden'||cs.visibility==='collapse'||cs.opacity==='0')return false;"
    "const r=el.getBoundingClientRect();"
    "return Boolean(r&&r.width>0&&r.height>0);};"
    "const findWrapper=(self,sels)=>{"
    "const doc=self.ownerDocument||document;"
    "const seen=new Set();"
    "const containing=[];"
    "const allVis=[];"
    "for(const sel of sels){"
    "for(const el of safeQsa(doc,sel)){"
    "if(seen.has(el))continue;seen.add(el);"
    "if(!isVis(el))continue;"
    "allVis.push(el);"
    "if(el.contains(self))containing.push(el);}}"
    "if(containing.length===1)return containing[0];"
    "if(containing.length>1)return null;"
    "if(allVis.length===1)return allVis[0];"
    "return null;};"
    "const legSig=root=>{"
    "const idAttrs=['id','data-event-id','data-market-id','data-selection-id','data-odds','data-suspended'];"
    "const parts=idAttrs.map(k=>root.hasAttribute(k)?`${k}=${root.getAttribute(k)}`:`${k}=`);"
    "for(const k of idAttrs){"
    "for(const c of safeQsa(root,`[${k}]`))parts.push(`c:${k}=${c.getAttribute(k)}`);}"
    "return parts.join(';');};"
    "const connected=Boolean(this&&this.isConnected);"
    "const visible=isVis(this);"
    "const ariaDis=connected?this.getAttribute('aria-disabled'):null;"
    "const enabled=connected&&!this.hasAttribute('disabled')&&!(ariaDis!==null&&ariaDis.trim().toLowerCase()==='true');"
    "const attrs={};"
    "if(connected){for(const k of (arg.attr_names||[])){attrs[k]=this.hasAttribute(k)?this.getAttribute(k):null;}}"
    "const tag_name=connected?(this.tagName||''):'';"
    "const inner_text=connected?(this.innerText??this.textContent??''):'';"
    "let value=null;"
    "if(connected&&String(tag_name).toUpperCase()==='INPUT'){"
    "const t=String(this.type||'').toLowerCase();"
    "let autofilled=false;try{autofilled=Boolean(this.matches&&this.matches(':autofill'));}catch(e){autofilled=false;}"
    "const auto=(this.getAttribute('autocomplete')??(this.form?this.form.getAttribute('autocomplete'):null)??'').trim();"
    "const sens=/password|passwd|passcode|otp|one.time|verification|security.code|sms.?code|2fa|mfa|(?<!\\bs)pin\\b|cvv|cvc|heslo|overovací/i;"
    "const safeAttr=!['id','name','aria-label','placeholder','title','data-test','data-atid'].some(k=>sens.test(this.getAttribute(k)||''));"
    "if(['text','number','tel'].includes(t)&&!autofilled&&(!auto||/^off$/i.test(auto))&&safeAttr){"
    "value=typeof this.value==='string'?this.value:'';"
    "}}"
    "const wrapper=connected?findWrapper(this,arg.wrapper_sels||[]):null;"
    "if(!wrapper){return {connected,visible,enabled,tag_name,inner_text,attrs,value,wrapper_found:false,wrapper_matches:false,leg_count:0,leg_sel:'',leg_sig:''};}"
    "const wrapper_text=String(wrapper.innerText??wrapper.textContent??'');"
    "const wrapper_matches=wrapper_text===arg.expected_wrapper_text;"
    "let leg_count=0;let leg_sel='';let leg_el=null;"
    "for(const sel of (arg.leg_sels||[])){"
    "const els=safeQsa(wrapper,sel).filter(isVis);"
    "if(els.length){leg_count=els.length;leg_sel=sel;leg_el=els[0];break;}}"
    "const leg_sig=(leg_count===1&&leg_el)?legSig(leg_el):'';"
    "return {connected,visible,enabled,tag_name,inner_text,attrs,value,wrapper_found:true,wrapper_matches,leg_count,leg_sel,leg_sig};"
    "}"
)


def _join_safe_css(selectors: Sequence[str]) -> Optional[str]:
    cleaned = [s.strip() for s in selectors if isinstance(s, str) and s.strip()]
    if len(cleaned) <= 1:
        return None
    for s in cleaned:
        if s.startswith(",") or s.endswith(",") or _UNJOINABLE_CSS_PSEUDO_RE.search(s):
            return None
    return ",".join(cleaned)


def _joined_css_query(
    target: BrowserElement | BrowserDriver,
    selectors: Sequence[str],
) -> Optional[list[BrowserElement]]:
    """On ActiveCdp*, run one joined DOM.querySelectorAll pre-check; None means fall back."""
    joined = _join_safe_css(selectors)
    if joined is None:
        return None
    try:
        if isinstance(target, ActiveCdpPageDriver):
            return target.query_all(joined)
        if isinstance(target, ActiveCdpElement):
            res = target._driver._send(
                "DOM.querySelectorAll",
                {"nodeId": target._node_id, "selector": joined},
            )
            return [
                ActiveCdpElement(target._driver, nid)
                for nid in (res.get("nodeIds") or ())
                if isinstance(nid, int) and nid > 0
            ]
    except BrowserDriverError:
        return None
    return None


class _MemoReadOnlyElement:
    """Single-call read-only cache wrapper for ActiveCdpElement during check_session_health."""

    def __init__(self, el: ActiveCdpElement, cache: dict[Any, Any]) -> None:
        self._el = el
        self._nid = el._id
        self._cache = cache

    def session_identity(self):
        return self._el.session_identity()

    def session_attributes(self):
        return self._el.session_attributes()

    def session_nodes(self, selector):
        return self._el.session_nodes(selector)

    def is_visible(self) -> bool:
        key = ("vis", self._nid)
        if key not in self._cache:
            self._cache[key] = self._el.is_visible()
        return self._cache[key]

    def is_enabled(self) -> bool:
        key = ("en", self._nid)
        if key not in self._cache:
            self._cache[key] = self._el.is_enabled()
        return self._cache[key]

    def inner_text(self) -> str:
        key = ("txt", self._nid)
        if key not in self._cache:
            self._cache[key] = self._el.inner_text()
        return self._cache[key]

    def text_content(self) -> Optional[str]:
        key = ("tc", self._nid)
        if key not in self._cache:
            self._cache[key] = self._el.text_content()
        return self._cache[key]

    def input_value(self) -> str:
        key = ("val", self._nid)
        if key not in self._cache:
            self._cache[key] = self._el.input_value()
        return self._cache[key]

    def get_attribute(self, name: str) -> Optional[str]:
        key = ("attr", self._nid, name.lower())
        if key not in self._cache:
            self._cache[key] = self._el.get_attribute(name)
        return self._cache[key]

    def query_all(self, selector: str) -> list[Any]:
        key = ("qsa_el", self._nid, selector)
        if key not in self._cache:
            self._cache[key] = [
                _MemoReadOnlyElement(sub, self._cache) if isinstance(sub, ActiveCdpElement) else sub
                for sub in self._el.query_all(selector)
            ]
        return self._cache[key]


# Probe each gate family only when the reader reaches it. A hit still goes
# through the reader's original priority, presence and visibility checks.
_GATE_GROUPS = {
    group[0]: (group, ",".join(group))
    for group in (
        waf._CLOUDFLARE_DOM_SELECTORS, waf._CAPTCHA_DOM_SELECTORS,
        waf._MAINTENANCE_DOM_SELECTORS, waf._GEO_BLOCK_DOM_SELECTORS,
        waf._EXPLICIT_LOGIN_WALL_SELECTORS, waf._BLOCKING_LOGIN_MODAL_SELECTORS,
    )
}


class _MemoReadOnlyDriver:
    """Single-call read-only cache wrapper around ActiveCdpPageDriver during check_session_health."""

    def __init__(self, driver: ActiveCdpPageDriver, *, initial_url: Optional[str] = None) -> None:
        self._driver = driver
        self._cache: dict[Any, Any] = {}
        self._url: Optional[str] = initial_url
        self._title: Optional[str] = None

    @property
    def url(self) -> str:
        if self._url is None:
            self._url = self._driver.url
        return self._url

    def title(self) -> str:
        if self._title is None:
            self._title = self._driver.title()
        return self._title

    def session_nodes(self, selector):
        return self._driver.session_nodes(selector)

    def query_all(self, selector: str) -> list[Any]:
        key = ("qsa", selector)
        if key not in self._cache:
            if selector in _GATE_GROUPS and type(self._driver).query_all is ActiveCdpPageDriver.query_all:
                group, joined = _GATE_GROUPS[selector]
                result = self._driver._read_document("DOM.querySelector", selector=joined)
                # A failed document read returns {}, not proof of absence.
                if result.get("nodeId") == 0:
                    for member in group:
                        self._cache[("qsa", member)] = []
                    return self._cache[key]
            self._cache[key] = [
                _MemoReadOnlyElement(el, self._cache) if isinstance(el, ActiveCdpElement) else el
                for el in self._driver.query_all(selector)
            ]
        return self._cache[key]


def _pick_attributes(el: BrowserElement, *names: str) -> tuple[Optional[str], ...]:
    """One fresh CDP read per identity check, never cached across actions."""
    if type(el) is not ActiveCdpElement:
        return tuple(el.get_attribute(name) for name in names)
    raw = el._driver._send("DOM.getAttributes", {"nodeId": el._node_id}).get("attributes")
    if not isinstance(raw, list) or len(raw) % 2:
        raise BrowserDriverError("Incomplete pick attributes")
    attrs = {raw[i].lower(): raw[i + 1] for i in range(0, len(raw), 2)}
    return tuple(attrs.get(name) for name in names)


_CONTROL_ATTRS = ("data-harness-trap", "data-unsafe-action", "type", "aria-label")


def _control_snapshot(el: ActiveCdpElement, extra: tuple[str, ...] = ()):
    names = _CONTROL_ATTRS + extra
    snap = el._call_on_remote(_CDP_STAKE_FIELD_SNAPSHOT_JS, [{"value": names}])
    if (not isinstance(snap, Mapping) or not isinstance(snap.get("attrs"), Mapping)
            or not isinstance(snap.get("inner_text"), str) or not all(k in snap["attrs"] for k in names)):
        raise BrowserDriverError("Incomplete control snapshot")
    return snap["attrs"], snap["inner_text"]


def _unsafe_control_values(attrs, text):
    return bool(
        attrs["data-harness-trap"] is not None or attrs["data-unsafe-action"] is not None
        or (attrs["type"] or "").strip().lower() == "submit"
        or _SUBMIT_TRAP_LABEL_RE.fullmatch(_norm_text(attrs["aria-label"]))
        or _SUBMIT_TRAP_LABEL_RE.fullmatch(_norm_text(text))
    )


def _is_unsafe_control(el: BrowserElement) -> bool:
    """Check whether an element looks like a submit/storno button or trap (never clicked during selection pick)."""
    if type(el) is ActiveCdpElement:
        return _unsafe_control_values(*_control_snapshot(el))
    if el.get_attribute("data-harness-trap") is not None or el.get_attribute("data-unsafe-action") is not None:
        return True
    if (el.get_attribute("type") or "").strip().lower() == "submit":
        return True
    return bool(_SUBMIT_TRAP_LABEL_RE.fullmatch(_norm_text(el.get_attribute("aria-label")))
                or _SUBMIT_TRAP_LABEL_RE.fullmatch(_norm_text(el.inner_text())))


@dataclass(frozen=True)
class _LegIdentity:
    request: tuple[str, str, Optional[str], str]
    event_id: Optional[str]
    evidence: tuple
    labels: tuple[str, str, str]


_SLIP_PRICE_RE = re.compile(r"(?<![\d.,])\d{1,4}[.,]\d{2,3}(?![\d.,])")
_SLIP_DAY_RE = re.compile(r"(?:dnes|zajtra|pozajtra|včera)\b[\s\d.,:|]*")


def _slip_lines(text: Any) -> tuple[str, ...]:
    """Labels of one slip leg without prices, day names and kick-off. Those change while the pick stays."""
    out = []
    for raw in str(text or "").splitlines():
        line = _SLIP_PRICE_RE.sub("", _norm_ci(raw)).strip(" •|")
        if re.search(r"[^\W\d_]", line) and not _SLIP_DAY_RE.fullmatch(line):
            out.append(line)
    return tuple(out)


@dataclass(frozen=True)
class _LegMark:
    """Our click on a slip proved empty produced this leg. For removal only, never for submit."""

    lines: tuple[str, ...]
    key: Optional[str]  # ``_leg_key`` of the leg itself, as first observed.

    def matches(self, info: Mapping[str, Any], key: Optional[str]) -> bool:
        return (key is not None and key == self.key and len(self.lines) >= 2
                and set(self.lines) <= set(_slip_lines(info.get("raw_text"))))


def _native_ids(el: BrowserElement, *, receipt: bool = False) -> Optional[tuple]:
    """Record both sources: losing a child ID is a change even if the row still agrees."""
    names = ("data-event-id", "data-market-id", "data-selection-id")
    if receipt:
        names += ("data-outcome", "data-ticket-id", "data-intent-id")
    if type(el) is ActiveCdpElement:
        try:
            rows = el._call_on_remote("""function(names) {
                if (!this.isConnected) return null;
                return names.map(k => {
                    const children = this.querySelectorAll('[' + k + ']');
                    return [this.getAttribute(k), children.length, children[0]?.getAttribute(k) ?? null];
                });
            }""", [{"value": names}])
        except BrowserDriverError:
            # Reparenting can invalidate the node between reading odds and proving identity.
            return None
        if not isinstance(rows, list) or len(rows) != len(names):
            return None
    else:
        rows = []
        for attr in names:
            own = el.get_attribute(attr)
            children = el.query_all(f"[{attr}]")
            rows.append((own, len(children), children[0].get_attribute(attr) if children else None))
    evidence = []
    for own, count, child in rows:
        if count > 1 or (own is not None and not own.strip()):
            return None
        if count and (not child or not child.strip() or (own is not None and own != child)):
            return None
        evidence.append((own, child))
    return tuple(evidence)


def _leg_key(el: BrowserElement, info: Mapping[str, Any]) -> Optional[str]:
    """Exact selection of one slip row, or None. Its text alone cannot tell two lines of one market apart."""
    native = _native_ids(el)
    # ``slip_key``: identity a bookmaker keeps outside the row's data attributes.
    slip_key = info.get("slip_key")
    if native is None or info.get("identity_conflict") or not (slip_key or any(native[2])):
        return None
    return json.dumps([native, slip_key])


def _validate_whole_euro_stake(stake_eur: Any) -> tuple[Optional[int], Optional[str]]:
    if isinstance(stake_eur, bool):
        return None, "stake_eur_must_be_whole_int_not_bool"
    if isinstance(stake_eur, float):
        return None, "stake_eur_must_be_whole_int_not_float"
    if not isinstance(stake_eur, int):
        return None, f"stake_eur_must_be_whole_int_got_{type(stake_eur).__name__}"
    if stake_eur <= 0:
        return None, f"stake_eur_must_be_positive_got_{stake_eur}"
    return stake_eur, None


def _expected_payout_bounds_cents(stake_cents: int, odds: Decimal) -> tuple[int, int]:
    """Return ``(floor_cents, rounded_cents)`` for exact ``stake_cents * odds``."""
    exact = Decimal(stake_cents) * odds
    floored = int(exact)
    rounded = int(exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return (floored, rounded)


def _payout_matches_expected(
    payout_cents: Optional[int], stake_cents: int, floor_pay: int, round_pay: int
) -> bool:
    return (
        payout_cents is not None
        and payout_cents > stake_cents
        and min(abs(payout_cents - floor_pay), abs(payout_cents - round_pay)) <= 2
    )


def _call_session_save_screenshot(
    save_fn: Callable[..., Any],
    *,
    step_seq: int,
    action: str,
    phase: str,
    png_bytes: bytes,
) -> Optional[str]:
    """Invoke ``AuditAttemptSession.save_screenshot`` cleanly and return artifact basename."""
    kwargs: dict[str, Any] = {
        "step_seq": step_seq,
        "action": action,
        "phase": phase,
        "png_bytes": png_bytes,
    }
    try:
        sig = inspect.signature(save_fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw:
            call_kw = kwargs
        else:
            call_kw = {k: v for k, v in kwargs.items() if k in params}
            if "png_bytes" not in params:
                for alt in ("data", "png", "content", "image_bytes"):
                    if alt in params:
                        call_kw[alt] = png_bytes
                        break
    except (TypeError, ValueError):
        call_kw = kwargs
    res = save_fn(**call_kw)
    if res is None:
        return None
    if isinstance(res, Path):
        return res.name
    return str(res)


def _call_session_save_dom(
    save_dom_fn: Callable[..., Any],
    *,
    step_seq: int,
    action: str,
    clean_dom: str,
) -> Optional[str]:
    """Invoke optional ``AuditAttemptSession.save_dom_snapshot`` cleanly and return artifact basename."""
    kwargs: dict[str, Any] = {
        "step_seq": step_seq,
        "action": action,
        "dom_html": clean_dom,
    }
    try:
        sig = inspect.signature(save_dom_fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw:
            call_kw = kwargs
        else:
            call_kw = {k: v for k, v in kwargs.items() if k in params}
            if "dom_html" not in params:
                for alt in ("html", "dom_snapshot", "content", "text"):
                    if alt in params:
                        call_kw[alt] = clean_dom
                        break
    except (TypeError, ValueError):
        call_kw = kwargs
    res = save_dom_fn(**call_kw)
    if res is None:
        return None
    if isinstance(res, Path):
        return res.name
    return str(res)


_SAFE_DOM_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}_dom\.html$")


def _write_dom_snapshot_0600(attempt_dir: Path, filename: str, clean_dom: str) -> str:
    """Atomically write sanitized DOM HTML inside ``attempt_dir`` with strict ``0600`` & ``O_NOFOLLOW``."""
    if not _SAFE_DOM_SNAPSHOT_NAME_RE.fullmatch(filename):
        raise ValueError(f"Unsafe DOM snapshot filename: {filename!r}")
    if os.path.islink(attempt_dir) or not attempt_dir.is_dir():
        raise ValueError(f"attempt_dir must be an existing non-symlink directory: {attempt_dir}")
    base_real = attempt_dir.resolve(strict=True)
    final_path = base_real / filename
    if os.path.islink(final_path):
        raise ValueError(f"Refusing to overwrite symlink DOM snapshot: {final_path}")
    tmp_path = base_real / f".tmp_{os.getpid()}_{secrets.token_hex(6)}_{filename}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    raw = clean_dom.encode("utf-8")
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write while saving DOM snapshot")
            written += n
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp_path, final_path)
    os.chmod(final_path, 0o600)
    return filename


def _resolve_expected_refund_cents(
    *,
    expected_refund_cents: Optional[int] = None,
    expected_stake_cents: Optional[int] = None,
    expected_stake_eur: Optional[int] = None,
) -> Optional[int]:
    """Validate and reconcile expected refund/stake aliases; raise ``ValueError`` on conflict."""
    resolved: Optional[int] = None
    if expected_stake_eur is not None:
        valid_eur, eur_err = _validate_whole_euro_stake(expected_stake_eur)
        if valid_eur is None:
            raise ValueError(f"Invalid expected_stake_eur: {eur_err}")
        resolved = valid_eur * 100
    if expected_stake_cents is not None:
        if (
            isinstance(expected_stake_cents, bool)
            or not isinstance(expected_stake_cents, int)
            or expected_stake_cents <= 0
        ):
            raise ValueError("expected_stake_cents must be a positive int")
        if resolved is not None and resolved != expected_stake_cents:
            raise ValueError("expected_stake_cents and expected_stake_eur disagree")
        resolved = expected_stake_cents
    if expected_refund_cents is not None:
        if (
            isinstance(expected_refund_cents, bool)
            or not isinstance(expected_refund_cents, int)
            or expected_refund_cents <= 0
        ):
            raise ValueError("expected_refund_cents must be a positive int")
        if resolved is not None and resolved != expected_refund_cents:
            raise ValueError("expected_refund_cents and expected_stake_cents/expected_stake_eur disagree")
        resolved = expected_refund_cents
    return resolved


def _is_ledger_debit_row(row: BrowserElement, desc: str, amt_txt: Optional[str]) -> bool:
    """Return True when a ledger row has explicit debit/stake-outflow markers (even if amount is unsigned)."""
    attr_parts: list[str] = []
    for attr_name in (
        "data-tx-type",
        "data-type",
        "data-entry-type",
        "data-direction",
        "data-ledger-source",
        "data-kind",
        "class",
    ):
        val = row.get_attribute(attr_name)
        if val:
            attr_parts.append(val.strip().lower())
    attr_blob = " ".join(attr_parts)
    if attr_blob:
        attr_tokens = set(re.split(r"[^a-z0-9]+", attr_blob))
        if attr_tokens & {"debit", "wager", "outflow", "negative", "minus", "withdrawal", "charge"}:
            return True
        if any(marker in attr_blob for marker in _LEDGER_DEBIT_ATTR_MARKERS):
            return True

    for raw_amt in (amt_txt, row.get_attribute("data-amount")):
        if raw_amt:
            stripped = _norm_text(raw_amt)
            if stripped.startswith(("-", "−")):
                return True

    desc_low = _norm_ci(desc)
    has_credit_hint = any(k in desc_low for k in _LEDGER_CREDIT_DESC_MARKERS) or any(
        k in attr_blob for k in ("credit", "refund", "storno")
    )
    if not has_credit_hint and any(k in desc_low for k in _LEDGER_DEBIT_DESC_MARKERS):
        return True
    return False


# ---------------------------------------------------------------------------
# Base Active Browser Execution Adapter
# ---------------------------------------------------------------------------


_hit_proofs: ContextVar[tuple[ExitStack, set[int]] | None] = ContextVar("hit_proofs", default=None)


def _hit_proof_scope(method):
    """Keep the original proof through the last click/fill/read, even across nested calls."""
    @wraps(method)
    def scoped(*args, **kwargs):
        with ExitStack() as cleanup:
            token = _hit_proofs.set((cleanup, set()))
            try:
                return method(*args, **kwargs)
            finally:
                _hit_proofs.reset(token)
    return scoped


def _profile_prepare(method):
    """Opt-in, thread-local dry-run timing. Never export arguments, URLs, payloads or IDs."""
    spans = frozenset((
        "_open_match", "_try_spa_goto", "_settle_page_after_goto", "goto", "oopif",
        "check_session_health", "_is_betslip_clean_empty", "_ensure_detail_view",
        "_find_detail_selection_button", "_find_selection_candidates", "_prepare_click_target",
        "_pick_matches_request", "_dispatch_click", "_betslip_leg_elements", "_read_betslip_leg_info",
        "_locate_stake_input", "fill", "_read_betslip_payout_cents", "_final_slip_matches",
        "_safe_screenshot", "_capture_dom_html", "_record_audit", "_scan_stake_cap_banner",
        "_wait_for_dom", "_detail_scan", "_retry_betslip_payout_recalc", "_locate_submit_button",
    ))
    commands = frozenset((
        "Page.navigate", "Page.captureScreenshot", "Page.getFrameTree", "Target.getTargets",
        "Target.attachToTarget", "Runtime.evaluate", "Runtime.callFunctionOn", "DOM.getBoxModel",
        "DOM.scrollIntoViewIfNeeded", "CSS.getComputedStyleForNode", "Input.dispatchMouseEvent",
        "Input.dispatchKeyEvent", "Input.insertText",
    ))
    send = ActiveCdpClient.send.__code__
    reads = (ActiveCdpClient.drain_events.__code__, ActiveCdpClient.pump_events.__code__)

    @wraps(method)
    def measured(self, *args, **kwargs):
        if (self._bookmaker not in ("FortunaSK", "MonacoBetSK")
                or not kwargs.get("allow_balance_below_stake")
                or os.environ.get(PHASE_B_LIVE_EXECUTION_ENV, "0") != "0"
                or not str(getattr(kwargs.get("audit"), "attempt_id", "")).startswith("profile-")
                or sys.getprofile() is not None):
            return method(self, *args, **kwargs)

        driver = getattr(self._driver, "top_driver", self._driver)
        client = getattr(driver, "_client", None)
        trace = []
        starts = {}
        requests = {}
        origin = time.monotonic_ns() // 1000

        def network(events):
            # Chromium TimeTicks and Python monotonic use CLOCK_MONOTONIC on the Linux host.
            for event in events:
                if len(trace) >= 2048:
                    break
                kind = event.get("method")
                params = event.get("params") or {}
                stamp = params.get("timestamp")
                if type(stamp) not in (float, int) or not 0 <= stamp < 1e12:
                    continue
                at = int(stamp * 1_000_000) - origin
                if at < 0:
                    continue
                key = (event.get("sessionId"), params.get("requestId"))
                if kind in ("Network.responseReceived", "Network.requestWillBeSent"):
                    name = params.get("type")
                    if name not in ("XHR", "Fetch", "Document"):
                        continue
                    if kind == "Network.requestWillBeSent":
                        if len(requests) < 2048 or key in requests:
                            requests[key] = (name, at)
                    else:
                        trace.append((name, requests.get(key, (name, at))[1], at))
                elif kind == "Network.loadingFailed":
                    requests.pop(key, None)
                elif kind == "Network.loadingFinished" and key in requests:
                    name, start = requests.pop(key)
                    trace.append((name + "Done", start, at))
                elif kind in ("Page.domContentEventFired", "Network.webSocketFrameReceived"):
                    trace.append((kind, at, at))

        def record(frame, event, result):
            if len(trace) >= 2048:
                return
            if event in ("c_call", "c_return") and result is time.sleep:
                name = "sleep"
            elif event in ("call", "return"):
                code = frame.f_code
                name = code.co_name
                if code is send:
                    cmd = frame.f_locals["method"]
                    name = cmd if cmd in commands else "CDP"
                    if cmd in ("Runtime.evaluate", "Runtime.callFunctionOn") and (
                        frame.f_locals["params"] or {}
                    ).get("awaitPromise"):
                        name += ".await"
                elif code is reads[0] or code is reads[1]:
                    name = "pump"
                    if event == "return" and result:
                        network(result)
                elif name not in spans:
                    return
            else:
                return
            now = time.monotonic_ns() // 1000 - origin
            if event in ("call", "c_call"):
                starts[id(frame), name] = now
            else:
                trace.append((name, starts.pop((id(frame), name), now), now))

        sys.setprofile(record)
        try:
            result = method(self, *args, **kwargs)
        finally:
            sys.setprofile(None)
        if isinstance(client, ActiveCdpClient):
            network(client._events)
        if "timings" in result.metadata:
            result.metadata["timings"]["trace_us"] = trace
        return result

    return measured


class BaseBrowserExecutionAdapter:
    """Shared active browser execution engine for logged-in Phase B bookmakers."""

    BOOKMAKER: str = ""
    # No production receipt selector has yet been verified to bind the full
    # native tuple. Neither preparation nor network status establishes this.
    receipt_binding_verified = False
    history_reread_verified = False
    _payout_may_blur = False
    _safe_odds_policies: frozenset[str] = frozenset()
    _submit_label_shows_stake = False  # True: the button reads "Staviť 5,00 €" and that amount must be our stake.
    _dry_submit_amount_re: Optional[re.Pattern[str]] = None
    # Set by the exec-broker for DRY-RUN only: durable ownership of the leg a click leaves behind.
    _pick_journal: Any = None

    def __init__(
        self,
        page_or_driver: Any,
        *,
        bookmaker: Optional[str] = None,
        selectors: Optional[ActiveSelectorMap] = None,
        audit: Any = None,
        pilot_guard: Optional[PilotArmGuard] = None,
        tickets_url: Optional[str] = None,
        ledger_url: Optional[str] = None,
        clock: Callable[[], float] = time.time,
        poll_interval_s: float = 0.15,
        action_timeout_s: float = 5.0,
        minimal_prep_screenshots: bool = False,
    ) -> None:
        raw_bm = bookmaker or self.BOOKMAKER
        if not raw_bm:
            raise ValueError("bookmaker must be specified")
        self._bookmaker = canonical_bookmaker(raw_bm)
        self._driver: BrowserDriver = ensure_driver(page_or_driver)
        self._selectors: ActiveSelectorMap = (
            selectors if selectors is not None else self._default_selector_map()
        )
        self._audit = audit
        self._audit_market: tuple[str, ...] = ()
        self._pilot_guard: PilotArmGuard = (
            pilot_guard if pilot_guard is not None else PilotArmGuard.disarmed()
        )
        self._tickets_url = tickets_url or self._selectors.default_tickets_url
        self._ledger_url = ledger_url or self._selectors.default_ledger_url
        self._clock = clock
        self._poll_interval_s = max(0.01, float(poll_interval_s))
        self._action_timeout_s = max(0.2, float(action_timeout_s))
        self._minimal_prep_screenshots = bool(minimal_prep_screenshots)
        self._last_prepare_click_scrolled: bool = True
        self._last_owned_prepared: Optional[PrepareLegResult] = None
        self._storno_rule = get_storno_rule(self._bookmaker)

    @property
    def minimal_prep_screenshots(self) -> bool:
        return self._minimal_prep_screenshots

    def _default_selector_map(self) -> ActiveSelectorMap:
        raise NotImplementedError("Subclasses must provide _default_selector_map()")

    @property
    def bookmaker(self) -> str:
        return self._bookmaker

    @property
    def driver(self) -> BrowserDriver:
        return self._driver

    @property
    def selectors(self) -> ActiveSelectorMap:
        return self._selectors

    @property
    def audit(self) -> Any:
        return self._audit

    @property
    def pilot_guard(self) -> PilotArmGuard:
        return self._pilot_guard

    @property
    def storno_window_seconds(self) -> Optional[int]:
        return self._storno_rule.window_seconds

    def _now(self, override: Optional[float] = None) -> float:
        return float(override) if override is not None else float(self._clock())

    def supervised_storno_evidence(self, prepared):
        rule = self._storno_rule
        if (not rule.is_verified_online_cancellable or prepared is not self._last_owned_prepared
                or not prepared.ready or not prepared.betslip_verified):
            return False
        if not rule.online_conditional:
            return True
        _, wrappers = self._query_visible(self._selectors.betslip_wrapper)
        if len(wrappers) != 1:
            return False
        # Never interpret a generic cancel button or an offer to enable storno as activation.
        return any(_norm_text(line).casefold() in ('storno aktivované', 'storno je aktívne', 'storno povolené')
                   for line in wrappers[0].inner_text().splitlines())

    def _resolve_audit(self, audit_override: Any) -> Any:
        return audit_override if audit_override is not None else self._audit

    # ------------------------------------------------------------------
    # Forensic audit recording (ZERO DOM mutation!)
    # ------------------------------------------------------------------

    def _safe_screenshot(self) -> Optional[bytes]:
        try:
            data = self._driver.screenshot(full_page=False)
            return bytes(data) if data else None
        except Exception:
            return None

    def _open_match(self, url, market_id, selection_id) -> NavigationResponse:
        return self._driver.goto(url)

    def _audit_market_selectors(self, market, market_id, selection_id):
        return ()

    def _capture_dom_html(self, selectors: Sequence[str] = ()) -> Optional[str]:
        def first(group):
            for sel in group:
                try:
                    if sel and isinstance(self._driver, ActiveCdpPageDriver):
                        # Audit needs the first match, not CDP handles for every odds cell.
                        node = self._driver._read_document("DOM.querySelector", selector=sel).get("nodeId")
                        if node == 0:
                            continue
                        if node:
                            html = ActiveCdpElement(self._driver, node).outer_html()
                        else:
                            html = self._driver.outer_html(sel)
                    else:
                        html = self._driver.outer_html(sel)
                    if html:
                        return html
                except Exception:
                    continue
            return ""

        # A document-sized snapshot can lose the entire ticket at the redaction byte limit.
        if self._audit_market and selectors in (self._selectors.betslip_wrapper, self._selectors.market_container_selectors):
            slip = first(self._selectors.betslip_wrapper)
            market = first(self._audit_market)
            if slip or market:
                return slip + "\n" + market
        return first(selectors) or first((None,)) or None

    def _record_audit(
        self,
        *,
        audit: Any = None,
        leg: Optional[str] = None,
        state: str,
        action: str,
        selector: Optional[str] = None,
        element_text: Optional[str] = None,
        click_xy: Optional[tuple[int, int]] = None,
        expected_odds: Optional[Decimal] = None,
        observed_odds: Optional[Decimal] = None,
        stake_eur: Optional[int] = None,
        stake_cents: Optional[int] = None,
        ticket_id: Optional[str] = None,
        outcome: str = "ok",
        error_code: Optional[str] = None,
        error: Optional[str] = None,
        before_screenshot: Optional[bytes] = None,
        after_screenshot: Optional[bytes] = None,
        dom_snapshot: Optional[str] = None,
        mark_click: bool = False,
        marker_source: Optional[str] = None,
        meta: Optional[Mapping[str, Any]] = None,
        codes_only: bool = False,
    ) -> Optional[int]:
        target_audit = self._resolve_audit(audit)
        if target_audit is None:
            return None
        record_fn = getattr(target_audit, "record_step", None)
        if not callable(record_fn):
            return None

        click_dict: Optional[dict[str, int]] = (
            {"x": int(click_xy[0]), "y": int(click_xy[1])} if click_xy is not None else None
        )
        exp_str = format(expected_odds, "f") if expected_odds is not None else None
        obs_str = format(observed_odds, "f") if observed_odds is not None else None
        eff_stake_cents = stake_cents if stake_cents is not None else (stake_eur * 100 if stake_eur is not None else None)
        frame_url = None if codes_only else sanitize_text(self._driver.url)

        eff_mark = bool(mark_click and click_dict is not None)
        if marker_source is not None and marker_source not in ("before", "after"):
            raise ValueError(f"marker_source must be 'before' or 'after', got {marker_source!r}")
        if marker_source == "after" and after_screenshot is not None:
            eff_marker_source = "after"
        elif marker_source == "before" and before_screenshot is not None:
            eff_marker_source = "before"
        else:
            eff_marker_source = "before" if before_screenshot is not None else "after"
        step_ts = self._now()

        from ..pilot_audit import AuditAttemptSession

        is_pilot_session = isinstance(target_audit, AuditAttemptSession)
        skip_auto_screenshot = (
            self._minimal_prep_screenshots
            and state == "PREPARE"
            and action in ("open_match", "check_login", "read_odds")
            and outcome == "ok"
            and error_code is None
            and error is None
        )
        if codes_only:
            before_screenshot = after_screenshot = dom_snapshot = element_text = ticket_id = None
            eff_stake_cents = stake_eur = obs_str = exp_str = click_dict = selector = None
            mark_click = eff_mark = False
        elif getattr(self, '_submit_trace', None) is not None:
            before_screenshot = after_screenshot = dom_snapshot = element_text = frame_url = None
            meta = None
            error = error_code if error else None
            mark_click = eff_mark = False
        elif is_pilot_session:
            if before_screenshot is None and after_screenshot is None and not skip_auto_screenshot:
                after_screenshot = self._safe_screenshot()
            if not dom_snapshot:
                dom_snapshot = self._capture_dom_html(self._selectors.betslip_wrapper)
            if action == "check_login":
                element_text = None
                meta = {k: v for k, v in (meta or {}).items() if k != "balance_minor"}

        sanitized_dom: Optional[str] = None
        dom_truncated = False
        if dom_snapshot is not None:
            if is_pilot_session:
                # AuditAttemptSession runs single-pass sanitize_dom_html (+ residuals) internally,
                # keeping sanitization off the hot path when async_artifacts=True.
                sanitized_dom = dom_snapshot
            else:
                from ..audit import sanitize_dom_html

                sanitized_dom, dom_truncated = sanitize_dom_html(dom_snapshot)

        candidate_kwargs: dict[str, Any] = {
            "bookmaker": self._bookmaker,
            "leg": leg,
            "state": state,
            "action": action,
            "selector": selector,
            "frame_url": frame_url,
            "element_text": element_text,
            "click_xy": click_dict,
            "expected_odds": exp_str,
            "observed_odds": obs_str,
            "stake_eur": stake_eur,
            "stake_cents": eff_stake_cents,
            "ticket_id": ticket_id,
            "outcome": outcome,
            "error_code": error_code,
            "error": error,
            "before_png": before_screenshot,
            "after_png": after_screenshot,
            "dom_html": sanitized_dom,
            "mark_click": eff_mark,
            "marker_source": eff_marker_source,
            "meta": dict(meta) if meta else None,
            "ts": step_ts,
        }

        # Filter cleanly against exact AuditRecorder.record_step signature,
        # AG-PILOT-CORE's duck-typed AuditAttemptSession (save_screenshot / filename-based,
        # including 5a345aa2 which accepts before_png/dom_html/ts without mark_click),
        # or custom unit-test stubs.
        try:
            sig = inspect.signature(record_fn)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            params = {}
            has_varkw = True

        save_screenshot_fn = getattr(target_audit, "save_screenshot", None)
        save_dom_fn = getattr(target_audit, "save_dom_snapshot", None)
        is_native_audit_recorder = ("before_png" in params) and ("mark_click" in params)
        is_filename_session = (
            callable(save_screenshot_fn) or callable(save_dom_fn)
        ) and not is_native_audit_recorder

        if is_filename_session:
            from ..audit import render_click_marker_png, sanitize_audit_meta

            raw_count = getattr(target_audit, "step_count", None)
            next_seq = (
                int(raw_count) + 1
                if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0
                else 1
            )

            before_name: Optional[str] = None
            after_name: Optional[str] = None
            marked_name: Optional[str] = None
            dom_name: Optional[str] = None

            if before_screenshot is not None and callable(save_screenshot_fn):
                before_name = _call_session_save_screenshot(
                    save_screenshot_fn,
                    step_seq=next_seq,
                    action=action,
                    phase="before",
                    png_bytes=before_screenshot,
                )
            if after_screenshot is not None and callable(save_screenshot_fn):
                after_name = _call_session_save_screenshot(
                    save_screenshot_fn,
                    step_seq=next_seq,
                    action=action,
                    phase="after",
                    png_bytes=after_screenshot,
                )
            if eff_mark and click_dict is not None and callable(save_screenshot_fn):
                src_png = (
                    after_screenshot
                    if (eff_marker_source == "after" and after_screenshot is not None)
                    else (before_screenshot if before_screenshot is not None else after_screenshot)
                )
                if src_png is not None and src_png.startswith(b"\x89PNG\r\n\x1a\n"):
                    marked_bytes = render_click_marker_png(src_png, click_dict)
                    marked_name = _call_session_save_screenshot(
                        save_screenshot_fn,
                        step_seq=next_seq,
                        action=action,
                        phase="marked",
                        png_bytes=marked_bytes,
                    )
            if sanitized_dom is not None:
                if callable(save_dom_fn):
                    dom_name = _call_session_save_dom(
                        save_dom_fn,
                        step_seq=next_seq,
                        action=action,
                        clean_dom=sanitized_dom,
                    )
                else:
                    attempt_dir = getattr(target_audit, "attempt_dir", None)
                    if attempt_dir is not None:
                        safe_act = re.sub(r"[^A-Za-z0-9_-]+", "_", str(action or "step")).strip("_") or "step"
                        dom_filename = f"{next_seq:03d}_{safe_act}_dom.html"
                        dom_name = _write_dom_snapshot_0600(Path(attempt_dir), dom_filename, sanitized_dom)
                    else:
                        dom_name = sanitized_dom

            meta_payload: dict[str, Any] = dict(meta) if meta else {}
            if dom_truncated:
                meta_payload["dom_truncated"] = True
            sanitized_meta = sanitize_audit_meta(meta_payload) if meta_payload else None

            session_kwargs: dict[str, Any] = {
                "bookmaker": self._bookmaker,
                "leg": leg,
                "state": state,
                "action": action,
                "selector": selector,
                "frame_url": frame_url,
                "element_text": element_text,
                "click_xy": click_dict,
                "expected_odds": exp_str,
                "observed_odds": obs_str,
                "stake_eur": stake_eur,
                "stake_cents": eff_stake_cents,
                "ticket_id": ticket_id,
                "outcome": outcome,
                "error_code": error_code,
                "error": error,
                "before_screenshot": before_name,
                "after_screenshot": after_name,
                "marked_screenshot": marked_name,
                "dom_snapshot": dom_name,
                "meta": sanitized_meta,
                "ts": step_ts,
            }
            if has_varkw:
                call_kwargs = session_kwargs
            else:
                call_kwargs = {k: v for k, v in session_kwargs.items() if k in params}
        elif has_varkw:
            call_kwargs = candidate_kwargs
        else:
            call_kwargs = {k: v for k, v in candidate_kwargs.items() if k in params}
            if "before_screenshot" in params and "before_png" not in params:
                call_kwargs["before_screenshot"] = before_screenshot
            if "after_screenshot" in params and "after_png" not in params:
                call_kwargs["after_screenshot"] = after_screenshot
            if "dom_snapshot" in params and "dom_html" not in params:
                call_kwargs["dom_snapshot"] = sanitized_dom

        res = record_fn(**call_kwargs)
        if isinstance(res, int):
            return res
        seq = getattr(res, "step_seq", None)
        if isinstance(seq, int):
            return seq
        if isinstance(res, Mapping) and isinstance(res.get("step_seq"), int):
            return int(res["step_seq"])
        if is_filename_session:
            after_count = getattr(target_audit, "step_count", None)
            if isinstance(after_count, int) and not isinstance(after_count, bool) and after_count > 0:
                return after_count
        return None

    # ------------------------------------------------------------------
    # Unique visible/enabled element resolution (fail-closed)
    # ------------------------------------------------------------------

    def _query_visible(
        self,
        selectors: Sequence[str],
        *,
        container: Optional[BrowserElement] = None,
    ) -> tuple[Optional[str], list[BrowserElement]]:
        root: BrowserElement | BrowserDriver = container if container is not None else self._driver
        for sel in selectors:
            els = root.query_all(sel)
            if not els:
                continue
            visible_els = [el for el in els if el.is_visible()]
            if visible_els:
                return sel, visible_els
        return None, []

    def _query_present(
        self,
        selectors: Sequence[str],
        *,
        container: Optional[BrowserElement] = None,
    ) -> tuple[Optional[str], list[BrowserElement]]:
        root: BrowserElement | BrowserDriver = container if container is not None else self._driver
        for sel in selectors:
            els = root.query_all(sel)
            if els:
                return sel, els
        return None, []

    def _assert_hit_target_safe(self, el: BrowserElement) -> Optional[str]:
        self._last_hit_error = None
        self._last_hit_refused_el = None
        fn = getattr(el, "assert_hit_target", None)
        if not callable(fn):
            return None
        scope = _hit_proofs.get()
        if scope is not None:
            cleanup, registered = scope
            if id(el) not in registered:
                dispose = getattr(el, "dispose_hit_proof", None)
                if callable(dispose):
                    cleanup.callback(dispose)
                    registered.add(id(el))
        try:
            fn()
        except ElementClickInterceptedError as exc:
            self._last_hit_error = exc  # type: ignore[attr-defined]
            self._last_hit_refused_el = el
            return sanitize_text(str(exc)) or "hit_target_intercepted"
        except BrowserDriverError as exc:
            self._last_hit_refused_el = el
            return sanitize_text(str(exc)) or "hit_target_unverifiable"
        return None

    def _input_failure(
        self, exc: BaseException, *, selector: Optional[str]
    ) -> tuple[str, dict[str, Any], str]:
        """Classify a pre-press input failure: obstruction vs plain driver error (never masked)."""
        brief = sanitize_text(str(exc))[:200]
        if isinstance(exc, ElementClickInterceptedError):
            return "hit_target_blocked", self._occlusion_meta(selector=selector, exc=exc), f"hit_target_blocked:{brief}"
        meta = {"input_error": brief, "selector": selector}
        if isinstance(exc, BrowserDriverError) and getattr(exc, "detail", None) is not None:
            evidence = self._occlusion_meta(selector=selector, exc=exc)
            if "occluder" in evidence:
                meta.update(evidence)
        return "input_driver_error", meta, f"input_driver_error:{brief}"

    def _occlusion_meta(self, *, selector: Optional[str], exc: Optional[BaseException] = None) -> dict[str, Any]:
        if exc is None:
            exc = getattr(self, "_last_hit_error", None)
        intercepted = isinstance(exc, ElementClickInterceptedError)
        meta: dict[str, Any] = {
            "hit_target": "blocked" if intercepted else "unverified",
            "hit_target_reason": "hit_target_intercepted" if intercepted else "not_intercepted",
            "hit_target_selector": selector,
            "hit_target_check": "assert_hit_target",
        }
        detail = getattr(exc, "detail", None)
        if not isinstance(detail, Mapping) or (not intercepted and detail.get("reason") != "occluded"):
            return meta

        # DOM tokens can contain account data even when they are syntactically valid CSS.
        reason = detail.get("reason")
        if reason in ("occluded", "detached", "invisible", "disabled", "inert", "opacity-zero",
                      "visibility-hidden", "pointer-events-none", "no-box", "moved-or-clipped",
                      "clipped", "hit-error", "no-hit"):
            meta["hit_reason"] = meta["hit_target_reason"] = reason
        for axis in ("cx", "cy"):
            val = detail.get(axis)
            if type(val) is int and -(2**31) <= val < 2**31:
                meta[axis] = val

        allowed = {"bonus-popup-toast", "bonus-manager-popup-root", "modal-overlay", "modal",
                   "overlay", "dialog", "backdrop", "portal-root", "close", "close-x",
                   "modal-close", "dialog-close", "promo-close", "btn-close"}
        for scope in ("occluder", "portal", "close"):
            marker = detail.get(scope)
            if not isinstance(marker, Mapping):
                continue
            sub: dict[str, Any] = {}
            if scope != "occluder" and type(marker.get("present")) is bool:
                sub["present"] = marker["present"]
            prefix = "host_" if scope == "portal" else ""
            tag = marker.get(prefix + "tag")
            if tag in ("div", "span", "button", "a", "input", "dialog", "section", "aside", "svg", "path", "other"):
                sub[prefix + "tag"] = tag
            tokens = marker.get(prefix + "class_tokens")
            if isinstance(tokens, list):
                classes = [t for t in tokens[:6] if type(t) is str and len(t) <= 64 and t in allowed]
                if classes:
                    sub[prefix + "classes"] = list(dict.fromkeys(classes))
            if sub:
                meta[scope] = sub
        meta.update(self._cover_read_meta(detail))
        return meta

    def _cover_read_meta(self, detail: Mapping) -> dict[str, Any]:
        """Diagnostic only, after a refusal: name the cover at the refused point.

        One read-only elementFromPoint through the refused element's own session. It
        never influences whether a click is allowed; any failure records nulls.
        """
        out: dict[str, Any] = {"cover": None, "cover_anchor": None, "cover_is_target": None}
        cx, cy = detail.get("cx"), detail.get("cy")
        el = getattr(self, "_last_hit_refused_el", None)
        if (type(cx) is not int or type(cy) is not int
                or not -(2**31) <= cx < 2**31 or not -(2**31) <= cy < 2**31
                or not isinstance(el, ActiveCdpElement)):
            return out
        try:
            reply = el._call_on_remote(_COVER_READ_JS, [{"value": [cx, cy]}])
        except Exception:
            return out
        if not isinstance(reply, Mapping):
            return out
        out["cover"] = self._cover_fields(reply.get("cover"))
        out["cover_anchor"] = self._cover_fields(reply.get("anchor"))
        if type(reply.get("is_target")) is bool:
            out["cover_is_target"] = reply["is_target"]
        return out

    @staticmethod
    def _cover_fields(raw: Any) -> Optional[dict[str, Any]]:
        """Python-side filter: static shapes only, never class names, text, ids or values."""
        if not isinstance(raw, Mapping):
            return None
        out: dict[str, Any] = {}
        tag = raw.get("tag")
        if isinstance(tag, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", tag):
            out["tag"] = tag
        position = raw.get("position")
        if position in ("static", "relative", "absolute", "fixed", "sticky"):
            out["position"] = position
        z_index = raw.get("z_index")
        if z_index == "auto" or (isinstance(z_index, str) and re.fullmatch(r"-?\d{1,10}", z_index)):
            out["z_index"] = z_index
        return out or None

    def _prepare_click_target(
        self,
        el: BrowserElement,
    ) -> tuple[Optional[tuple[int, int]], Optional[str]]:
        self._last_hit_error = None
        self._last_prepare_click_scrolled = True
        if isinstance(el, ActiveCdpElement) and callable(getattr(el, "assert_hit_target", None)):
            snap: Any = None
            try:
                snap = el._call_on_remote(_CDP_CLICK_TARGET_PRECHECK_JS)
            except Exception:
                snap = None
            if (
                isinstance(snap, Mapping)
                and isinstance(snap.get("visible"), bool)
                and isinstance(snap.get("enabled"), bool)
            ):
                if not snap["visible"]:
                    return None, "element_not_visible"
                if not snap["enabled"]:
                    return None, "element_disabled"
                if snap.get("in_viewport") is True:
                    x = snap.get("x")
                    y = snap.get("y")
                    width = snap.get("width")
                    height = snap.get("height")
                    if (
                        all(
                            isinstance(v, (int, float))
                            and not isinstance(v, bool)
                            and math.isfinite(float(v))
                            for v in (x, y, width, height)
                        )
                        and float(width) > 0.0
                        and float(height) > 0.0
                    ):
                        hit_err = self._assert_hit_target_safe(el)
                        if hit_err is not None:
                            return None, f"hit_target_blocked:{hit_err}"
                        center_xy = (
                            int(round(float(x) + float(width) / 2.0)),
                            int(round(float(y) + float(height) / 2.0)),
                        )
                        self._last_prepare_click_scrolled = False
                        return center_xy, None
        if not el.is_visible():
            return None, "element_not_visible"
        if not el.is_enabled():
            return None, "element_disabled"
        hit_err = self._assert_hit_target_safe(el)
        if hit_err is not None:
            return None, f"hit_target_blocked:{hit_err}"
        el.scroll_into_view()
        box = el.bounding_box()
        if box is None or not box.is_valid:
            return None, "element_missing_bounding_box"
        # Re-validate after scroll: element may have moved under an overlay.
        hit_err2 = self._assert_hit_target_safe(el)
        if hit_err2 is not None:
            return None, f"hit_target_blocked:{hit_err2}"
        return box.center_xy, None

    # ------------------------------------------------------------------
    # 1. check_session_health()
    # ------------------------------------------------------------------

    def _detect_2fa_challenge(self, body_low: str) -> Optional[str]:
        if self._selectors.two_fa_selectors:
            joined_els = (
                _joined_css_query(self._driver, self._selectors.two_fa_selectors)
                if isinstance(self._driver, ActiveCdpPageDriver)
                else None
            )
            if joined_els is None or joined_els:
                for sel in self._selectors.two_fa_selectors:
                    els = self._driver.query_all(sel)
                    if any(el.is_visible() for el in els):
                        return f"2fa_selector:{sel}"
        for marker in _TWO_FA_TEXT_MARKERS:
            if marker in body_low:
                return f"2fa_text:{marker}"
        return None

    def _should_ignore_dormant_password_gate(self, gate: AccessGateVerdict) -> bool:
        """Hook for bookmakers whose normal logged-in pages embed a dormant hidden password input."""
        del gate
        return False

    def _detect_bookmaker_logged_out(self, body_raw: str) -> Optional[str]:
        """Bookmaker-specific logged-out / expired-session detector hook."""
        del body_raw
        return None

    def _detect_logged_out(self, body_raw: str, gate: AccessGateVerdict) -> Optional[str]:
        bm_reason = self._detect_bookmaker_logged_out(body_raw)
        if bm_reason is not None:
            return bm_reason
        if gate.signals.has_login_input and not self._should_ignore_dormant_password_gate(gate):
            return "login_password_input_visible"
        if self._selectors.logged_out_indicators:
            joined_els = (
                _joined_css_query(self._driver, self._selectors.logged_out_indicators)
                if isinstance(self._driver, ActiveCdpPageDriver)
                else None
            )
            if joined_els is None or joined_els:
                for sel in self._selectors.logged_out_indicators:
                    els = self._driver.query_all(sel)
                    if any(el.is_visible() for el in els):
                        return f"logged_out_selector:{sel}"
        markers = self._selectors.guest_text_markers
        if markers:
            body_lines = {_norm_text(ln) for ln in body_raw.splitlines()}
            for marker in markers:
                if marker and marker in body_lines:
                    return f"guest_marker_text:{marker}"
        return None

    def _read_logged_in_and_balance(self) -> tuple[bool, Optional[int], Optional[str], Optional[str]]:
        logged_in_sel: Optional[str] = None
        for sel in self._selectors.logged_in_indicators:
            els = self._driver.query_all(sel)
            if any(el.is_visible() for el in els):
                logged_in_sel = sel
                break

        balance_minor, text, balance_sel = read_session_balance(self._driver.query_all, self._selectors.balance_display)
        balance_text = sanitize_text(_norm_text(text)) if text else None
        is_logged_in = bool(logged_in_sel is not None or balance_minor is not None)
        matched_sel = logged_in_sel or balance_sel
        return is_logged_in, balance_minor, balance_text, matched_sel

    def _offline_session_document(self, current: str, reported: str) -> bool:
        return current.startswith(("http://127.0.0.1:", "http://localhost:"))

    def check_session_health(
        self,
        *,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
        record_audit: bool = True,
        state: str = "SESSION_CHECK",
        audit: Any = None,
        leg: Optional[str] = None,
    ) -> SessionHealthResult:
        """Fail-closed logged-in session health check (logout / 2FA / CAPTCHA / WAF / balance)."""
        now = self._now(observed_at)
        raw_url = self._driver.url
        page_url = sanitize_text(raw_url)
        memo_driver: Optional[_MemoReadOnlyDriver] = (
            _MemoReadOnlyDriver(self._driver, initial_url=raw_url)
            if isinstance(self._driver, ActiveCdpPageDriver)
            else None
        )
        ro_view = (
            ReadOnlyDriverPageView(memo_driver)
            if memo_driver is not None
            else self._driver.readonly_page_view()
        )
        nav = _extract_response_meta(response_meta)
        gate = detect_access_gate(
            ro_view,
            self._bookmaker,
            response_meta=nav,
            observed_at=now,
        )

        status = SessionHealthStatus.NEEDS_ATTENTION
        logged_in = False
        healthy = False
        needs_attention = True
        attention_reason: Optional[str] = None
        anomaly = AnomalyCode.NONE
        balance_minor: Optional[int] = None
        balance_text: Optional[str] = None
        matched_sel: Optional[str] = None
        detail = ""
        resolved = False

        # A redirect is historical evidence. Inspect the final document independently
        # before treating a trusted login screen as a guest.
        reported_url = nav.get("url") or raw_url
        problem, final_login = check_navigation(
            self._bookmaker, raw_url, reported_url, nav.get("redirect_chain", ()),
            offline=not nav.get("redirect_chain") and self._offline_session_document(raw_url, reported_url),
        )
        if gate.kind == AccessGateKind.HTTP_REDIRECT_302 and nav.get("status") == 200 and final_login and not problem:
            gate = detect_access_gate(ro_view, self._bookmaker, observed_at=now)
        if nav.get("status") is not None:
            problem = problem or http_problem(nav["status"])
        if problem and (nav.get("redirect_chain") or gate.kind == AccessGateKind.LOGIN_REQUIRED
                        or nav.get("status") is not None or raw_url.startswith(("https://", "http://"))):
            if gate.kind in (AccessGateKind.NONE, AccessGateKind.HTTP_REDIRECT_302, AccessGateKind.LOGIN_REQUIRED):
                resolved = True
                detail = attention_reason = problem
                anomaly = AnomalyCode.ACCESS_DENIED_WAF
        ignored_dormant_pw_gate = bool(gate.blocked and self._should_ignore_dormant_password_gate(gate))
        login_wall = (gate.kind == AccessGateKind.LOGIN_REQUIRED and not ignored_dormant_pw_gate
                      and gate.reason.startswith(("login_wall_", "login_url_path:", "login_title:")))
        effective_gate = AccessGateKind.NONE if ignored_dormant_pw_gate else gate.kind

        # 1. Hard access gates (Cloudflare/WAF/CAPTCHA/login wall/HTTP 401/403/407/429/etc.)
        if not resolved and gate.blocked and not ignored_dormant_pw_gate and not login_wall:
            resolved = True
            detail = f"{gate.kind.value}:{gate.reason}"
            if gate.kind == AccessGateKind.CAPTCHA:
                status = SessionHealthStatus.NEEDS_ATTENTION
                needs_attention = True
                attention_reason = detail
                anomaly = AnomalyCode.CHALLENGE_2FA_CAPTCHA
            elif gate.kind == AccessGateKind.HTTP_407_PROXY_AUTH:
                status = SessionHealthStatus.NEEDS_ATTENTION
                needs_attention = True
                attention_reason = detail
                anomaly = AnomalyCode.PROXY_ERROR
            else:
                status = SessionHealthStatus.NEEDS_ATTENTION
                needs_attention = True
                attention_reason = detail
                anomaly = AnomalyCode.ACCESS_DENIED_WAF

        # 2. Bookmaker-specific extra CAPTCHA / WAF interstitial selectors
        if not resolved and self._selectors.extra_captcha_selectors:
            captcha_els = (
                _joined_css_query(self._driver, self._selectors.extra_captcha_selectors)
                if isinstance(self._driver, ActiveCdpPageDriver)
                else None
            )
            if captcha_els is None or captcha_els:
                for sel in self._selectors.extra_captcha_selectors:
                    if any(el.is_visible() for el in self._driver.query_all(sel)):
                        resolved = True
                        status = SessionHealthStatus.NEEDS_ATTENTION
                        needs_attention = True
                        detail = f"captcha_selector:{sel}"
                        attention_reason = detail
                        anomaly = AnomalyCode.CHALLENGE_2FA_CAPTCHA
                        matched_sel = sel
                        break
        if not resolved and self._selectors.extra_waf_selectors:
            waf_els = (
                _joined_css_query(self._driver, self._selectors.extra_waf_selectors)
                if isinstance(self._driver, ActiveCdpPageDriver)
                else None
            )
            if waf_els is None or waf_els:
                for sel in self._selectors.extra_waf_selectors:
                    if any(el.is_visible() for el in self._driver.query_all(sel)):
                        resolved = True
                        status = SessionHealthStatus.NEEDS_ATTENTION
                        needs_attention = True
                        detail = f"waf_selector:{sel}"
                        attention_reason = detail
                        anomaly = AnomalyCode.ACCESS_DENIED_WAF
                        matched_sel = sel
                        break

        # 3. 2FA / OTP / SMS verification challenge (read body lazily, reusing single-call cache)
        body_raw = ""
        if not resolved:
            body_source: Any = memo_driver if memo_driver is not None else self._driver
            body_els = body_source.query_all("body")
            body_raw = body_els[0].inner_text() if body_els else ""
            body_low = body_raw.lower()
            two_fa = self._detect_2fa_challenge(body_low)
            if two_fa is not None:
                resolved = True
                status = SessionHealthStatus.NEEDS_ATTENTION
                needs_attention = True
                detail = two_fa
                attention_reason = two_fa
                anomaly = AnomalyCode.CHALLENGE_2FA_CAPTCHA

        # 4. Logged-out / guest / login form (active mode REQUIRES authenticated session!)
        if not resolved:
            logged_out_reason = self._detect_logged_out(body_raw, gate)
            if not logged_out_reason and (login_wall or final_login):
                logged_out_reason = "login_wall"
            is_in, bal_minor, bal_txt, sel_used = self._read_logged_in_and_balance()
            if is_in and session_denied(self._driver.query_all, bookmaker=self.bookmaker):
                logged_out_reason = "conflicting_session"
            issue = marker_problem(is_in, bool(logged_out_reason))
            if issue == "conflicting_session":
                detail = attention_reason = issue
                anomaly = AnomalyCode.DOM_SELECTOR_MISSING
            elif logged_out_reason is not None:
                status = SessionHealthStatus.LOGGED_OUT
                needs_attention = False
                attention_reason = None
                detail = logged_out_reason
                anomaly = AnomalyCode.LOGGED_OUT
                effective_gate = AccessGateKind.NONE
            elif is_in:
                status = SessionHealthStatus.LOGGED_IN
                logged_in = True
                healthy = True
                needs_attention = False
                attention_reason = None
                anomaly = AnomalyCode.NONE
                balance_minor = bal_minor
                balance_text = bal_txt
                matched_sel = sel_used
                detail = "ok"
            else:
                status = SessionHealthStatus.NEEDS_ATTENTION
                logged_in = False
                healthy = False
                needs_attention = True
                detail = "logged_in_indicator_missing"
                attention_reason = detail
                anomaly = AnomalyCode.DOM_SELECTOR_MISSING

        audit_seq: Optional[int] = None
        eff_audit = self._resolve_audit(audit)
        if record_audit and eff_audit is not None:
            skip_check_login_shot = (
                self._minimal_prep_screenshots
                and state == "PREPARE"
                and healthy
                and anomaly == AnomalyCode.NONE
            )
            shot = None if skip_check_login_shot else self._safe_screenshot()
            dom_html = self._capture_dom_html(
                (*self._selectors.logged_in_indicators, *self._selectors.logged_out_indicators, "header")
            )
            audit_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state=state,
                action="check_login",
                selector=matched_sel,
                element_text=None,
                outcome="ok" if healthy else status.value,
                error_code=None if anomaly == AnomalyCode.NONE else anomaly.value,
                error=None if healthy else detail,
                after_screenshot=shot,
                dom_snapshot=dom_html,
                meta={
                    "logged_in": logged_in,
                    "status": status.value,
                    "anomaly_code": anomaly.value,
                    "gate_kind": effective_gate.value,
                    "balance_present": balance_minor is not None,
                },
            )

        return SessionHealthResult(
            bookmaker=self._bookmaker,
            status=status,
            logged_in=logged_in,
            healthy=healthy,
            needs_attention=needs_attention,
            attention_reason=attention_reason,
            balance_minor=balance_minor,
            balance_text=balance_text,
            currency="EUR",
            checked_at=now,
            gate=effective_gate,
            anomaly_code=anomaly,
            detail=detail,
            page_url=page_url,
            audit_step_seq=audit_seq,
            metadata={"selector": matched_sel, "selector_status": self._selectors.selector_status},
        )

    # ------------------------------------------------------------------
    # Betslip inspection helpers (overridable by bookmaker subclasses)
    # ------------------------------------------------------------------

    def _betslip_root(self) -> Optional[BrowserElement]:
        if isinstance(self._driver, ActiveCdpPageDriver):
            wrappers = self._selectors.betslip_wrapper
            joined_els = self._driver.query_all(wrappers[0]) if len(wrappers) == 1 else _joined_css_query(self._driver, wrappers)
            if joined_els is not None:
                if not joined_els:
                    return None
                if len(joined_els) == 1:
                    return joined_els[0]
        _sel, vis = self._query_visible(self._selectors.betslip_wrapper)
        if vis:
            return vis[0]
        _sel2, pres = self._query_present(self._selectors.betslip_wrapper)
        return pres[0] if pres else None

    def _betslip_leg_elements(self) -> list[BrowserElement]:
        root = self._betslip_root()
        if root is not None:
            for sel in self._selectors.betslip_leg:
                els = [el for el in root.query_all(sel) if _ticket_visible(el)]
                if els:
                    return els
        for sel in self._selectors.betslip_leg:
            els = [el for el in self._driver.query_all(sel) if _ticket_visible(el)]
            if els:
                return els
        return []

    def _is_betslip_clean_empty(self) -> tuple[bool, str]:
        empty, reason = self._read_betslip_empty()
        if not empty:
            return empty, reason
        return self._empty_proof_true()

    def _empty_proof_true(self, drv=None) -> tuple[bool, str]:
        """Empty counts only with one live read after the empty reads; a broken transport never reads as empty."""
        drv = self._driver if drv is None else drv
        if not isinstance(drv, ActiveCdpPageDriver):
            return True, "ok"
        if getattr(getattr(drv, "_client", None), "is_broken", False):
            return False, "driver_connection_lost"
        try:
            drv._send("Runtime.evaluate", {"expression": "1", "returnByValue": True})
        except (BrowserDriverError, TimeoutError):
            return False, "driver_connection_lost"
        return True, "ok"

    def _read_betslip_empty(self) -> tuple[bool, str]:
        s = self._selectors
        if isinstance(self._driver, ActiveCdpPageDriver) and s.betslip_empty_texts:
            # Only short-circuit on affirmative wrapper text with no competing evidence anywhere.
            blockers = _join_safe_css((*s.betslip_leg, *s.betslip_remove_marker, *s.betslip_count))
            if blockers and ":scope" not in blockers:
                root = self._betslip_root()
                if type(root) is ActiveCdpElement:
                    text = root._call_on_remote("""function(blockers) {
                        if (!this.isConnected || this.ownerDocument.querySelector(blockers)) return null;
                        return this.innerText;
                    }""", [{"value": blockers}])
                    scope_txt = _norm_ci(text)
                    if scope_txt and any(_norm_ci(t) in scope_txt for t in s.betslip_empty_texts):
                        return True, "ok"
        legs = self._betslip_leg_elements()
        if legs:
            return False, f"betslip_has_existing_legs:{len(legs)}"
        for sel in self._selectors.betslip_remove_marker:
            if any(el.is_visible() for el in self._driver.query_all(sel)):
                return False, f"betslip_has_remove_control:{sel}"
        for sel in self._selectors.betslip_count:
            els = [el for el in self._driver.query_all(sel) if el.is_visible()]
            if els:
                m = re.search(r"\b([0-9]+)\b", els[0].inner_text())
                if m and int(m.group(1)) > 0:
                    return False, f"betslip_count_nonzero:{m.group(1)}"

        has_empty_marker = False
        for sel in self._selectors.betslip_empty_markers:
            els = [el for el in self._driver.query_all(sel) if el.is_visible()]
            if not els:
                continue
            txt = _norm_ci(els[0].inner_text())
            if not self._selectors.betslip_empty_texts:
                has_empty_marker = True
                break
            if any(_norm_ci(marker) in txt for marker in self._selectors.betslip_empty_texts):
                has_empty_marker = True
                break
        if not has_empty_marker and self._selectors.betslip_empty_texts:
            root = self._betslip_root()
            scope_txt = _norm_ci(root.inner_text()) if root is not None else ""
            if any(_norm_ci(marker) in scope_txt for marker in self._selectors.betslip_empty_texts):
                has_empty_marker = True

        if self._selectors.require_empty_marker_before_pick and not has_empty_marker:
            return False, "betslip_empty_marker_missing"
        return True, "ok"

    def _read_betslip_leg_info(self, leg_el: BrowserElement) -> dict[str, Any]:
        if isinstance(leg_el, ActiveCdpElement):
            snap = leg_el._call_on_remote(
                _CDP_BETSLIP_LEG_INFO_JS,
                [{
                    "value": {
                        "sel_id_sels": list(self._selectors.betslip_selection_id),
                        "match_sels": list(self._selectors.betslip_match),
                        "selection_sels": list(self._selectors.betslip_selection),
                        "odds_sels": list(self._selectors.betslip_odds),
                        "suspended_sels": list(self._selectors.betslip_suspended),
                    }
                }],
            )
            if isinstance(snap, Mapping):
                raw_text = str(snap.get("raw_text") or "")
                sel_id = snap.get("data_selection_id")
                if sel_id is not None:
                    sel_id = str(sel_id)
                conflicting = bool(snap.get("identity_conflict"))
                match_text = str(snap.get("match_text") or "")
                selection_text = str(snap.get("selection_text") or "")
                raw_odds_text = str(snap.get("raw_odds_text") or "")
                live_odds = parse_odds_decimal(raw_odds_text) if raw_odds_text else None
                if live_odds is None:
                    attr_odds = snap.get("data_odds")
                    if attr_odds:
                        live_odds = parse_odds_decimal(str(attr_odds))
                if live_odds is None:
                    live_odds = _extract_odds_from_text(raw_text)
                suspended = bool(snap.get("suspended"))
                if not suspended and str(snap.get("data_suspended") or "").strip().lower() == "true":
                    suspended = True
                return {
                    "selection_id": sel_id,
                    "identity_conflict": conflicting,
                    "match_text": match_text,
                    "selection_text": selection_text,
                    "live_odds": live_odds,
                    "suspended": suspended,
                    "offer_suspended": suspended,
                    "raw_text": raw_text,
                    "full_text": _norm_text(raw_text),
                }

        raw_text = leg_el.inner_text()
        sel_id = leg_el.get_attribute("data-selection-id")
        conflicting = False
        for selector in self._selectors.betslip_selection_id:
            children = leg_el.query_all(selector)
            if not children:
                continue
            child_id = children[0].get_attribute("data-selection-id")
            conflicting = len(children) != 1 or not child_id or (sel_id is not None and child_id != sel_id)
            sel_id = child_id
            break

        match_text = _first_element_text(leg_el, self._selectors.betslip_match) or ""
        selection_text = _first_element_text(leg_el, self._selectors.betslip_selection) or ""
        raw_odds_text = _first_element_text(leg_el, self._selectors.betslip_odds)
        live_odds = parse_odds_decimal(raw_odds_text) if raw_odds_text else None
        if live_odds is None:
            attr_odds = leg_el.get_attribute("data-odds")
            if attr_odds:
                live_odds = parse_odds_decimal(attr_odds)
        if live_odds is None:
            live_odds = _extract_odds_from_text(raw_text)

        suspended = any(
            any(s_el.is_visible() for s_el in leg_el.query_all(s)) for s in self._selectors.betslip_suspended
        )
        if not suspended and (leg_el.get_attribute("data-suspended") or "").strip().lower() == "true":
            suspended = True

        return {
            "selection_id": sel_id,
            "identity_conflict": conflicting,
            "match_text": match_text,
            "selection_text": selection_text,
            "live_odds": live_odds,
            "suspended": suspended,
            "offer_suspended": suspended,
            "raw_text": raw_text,
            "full_text": _norm_text(raw_text),
        }

    def _scan_stake_cap_banner(self) -> StakeCapBanner:
        if isinstance(self._driver, ActiveCdpPageDriver):
            joined_els = _joined_css_query(self._driver, self._selectors.stake_cap_banner)
            if joined_els is not None and not joined_els:
                return StakeCapBanner.none(selector_status=self._selectors.selector_status)
        for sel in self._selectors.stake_cap_banner:
            els = self._driver.query_all(sel)
            for el in els:
                if not el.is_visible():
                    continue
                txt = _norm_text(el.inner_text())
                if not txt:
                    continue
                parsed = parse_stake_cap_text(
                    txt,
                    selector_used=sel,
                    selector_status=self._selectors.selector_status,
                )
                if parsed.detected:
                    return parsed
                amt = parse_eur_cents(txt)
                return StakeCapBanner(
                    detected=True,
                    raw_text=txt,
                    requested_stake_cents=None,
                    offered_max_stake_cents=amt,
                    selector_used=sel,
                    selector_status=self._selectors.selector_status,
                )
        return StakeCapBanner.none(selector_status=self._selectors.selector_status)

    def _read_betslip_payout_cents(self) -> Optional[int]:
        root = self._betslip_root()
        if not self._selectors.betslip_payout:
            return None
        selector = ",".join(self._selectors.betslip_payout)
        els = root.query_all(selector) if root is not None else self._driver.query_all(selector)
        if not els and root is not None:
            els = self._driver.query_all(selector)
        vis = [el for el in els if _ticket_visible(el)]
        return parse_eur_cents(vis[0].inner_text()) if len(vis) == 1 else None

    def _retry_betslip_payout_recalc(
        self,
        *,
        stake_el: BrowserElement,
        stake_sel: Optional[str],
        stake_cents: int,
        floor_pay: int,
        round_pay: int,
        initial_payout: Optional[int],
    ) -> Optional[int]:
        del stake_el, stake_sel, stake_cents, floor_pay, round_pay
        return initial_payout

    def _has_any_in_root_or_driver(
        self,
        root: Optional[BrowserElement],
        selectors: Sequence[str],
    ) -> bool:
        if root is not None:
            root_hit = _joined_css_query(root, selectors) if isinstance(root, ActiveCdpElement) else None
            if root_hit is not None and root_hit:
                return True
            if root_hit is None:
                return True
        if isinstance(self._driver, ActiveCdpPageDriver):
            drv_hit = _joined_css_query(self._driver, selectors)
            if drv_hit is not None and not drv_hit:
                return False
        return True

    def _locate_stake_input(self) -> tuple[Optional[str], Optional[BrowserElement], Optional[str]]:
        root = self._betslip_root()
        if not self._has_any_in_root_or_driver(root, self._selectors.betslip_stake_input):
            return None, None, "stake_input_not_found"
        for sel in self._selectors.betslip_stake_input:
            els = root.query_all(sel) if root is not None else self._driver.query_all(sel)
            if not els and root is not None:
                els = self._driver.query_all(sel)
            vis = [el for el in els if _ticket_visible(el)]
            if not vis:
                continue
            if len(vis) > 1:
                return sel, None, f"stake_input_ambiguous:{len(vis)}"
            field_el = vis[0]
            if type(field_el) is ActiveCdpElement:
                attrs, text = _control_snapshot(field_el, ("disabled", "aria-disabled"))
                if _unsafe_control_values(attrs, text):
                    return sel, None, "stake_input_unsafe_control"
                if attrs["disabled"] is not None or (attrs["aria-disabled"] or "").strip().lower() == "true":
                    return sel, None, "stake_input_disabled"
            else:
                if _is_unsafe_control(field_el):
                    return sel, None, "stake_input_unsafe_control"
                if not field_el.is_enabled():
                    return sel, None, "stake_input_disabled"
            return sel, field_el, None
        return None, None, "stake_input_not_found"

    def _locate_submit_button(self) -> tuple[Optional[str], Optional[BrowserElement], Optional[str]]:
        root = self._betslip_root()
        if not self._has_any_in_root_or_driver(root, self._selectors.submit_button):
            return None, None, "submit_button_not_found"
        for sel in self._selectors.submit_button:
            els = root.query_all(sel) if root is not None else self._driver.query_all(sel)
            if not els and root is not None:
                els = self._driver.query_all(sel)
            vis = [el for el in els if el.is_visible()]
            if not vis:
                continue
            if len(vis) > 1:
                return sel, None, f"submit_button_ambiguous:{len(vis)}"
            btn = vis[0]
            if not btn.is_enabled():
                return sel, btn, "submit_button_disabled"
            return sel, btn, None
        return None, None, "submit_button_not_found"

    # ------------------------------------------------------------------
    # Selection locator hook (overridable by FortunaSK / NikeSK)
    # ------------------------------------------------------------------

    def _selection_matches_target(
        self,
        el: BrowserElement,
        *,
        market: str,
        selection: str,
        selection_id: Optional[str],
        market_id: Optional[str],
    ) -> bool:
        if selection_id:
            el_sid = (
                el.get_attribute("data-selection-id")
                or el.get_attribute("data-id")
                or el.get_attribute("data-outcome-id")
            )
            if el_sid and el_sid.strip() == selection_id.strip():
                if market_id:
                    el_mid = el.get_attribute("data-market-id")
                    if el_mid and el_mid.strip() != market_id.strip():
                        return False
                return True
            if el_sid and el_sid.strip() != selection_id.strip():
                return False

        target_sel = _norm_ci(selection)
        target_mkt = _norm_ci(market)

        el_mkt = _norm_ci(el.get_attribute("data-market") or el.get_attribute("data-market-name"))
        if target_mkt and el_mkt and el_mkt != target_mkt:
            return False

        el_sel_attr = _norm_ci(
            el.get_attribute("data-selection")
            or el.get_attribute("data-selection-name")
            or el.get_attribute("aria-label")
        )
        if el_sel_attr and el_sel_attr == target_sel:
            return True

        label_text = _first_element_text(el, self._selectors.selection_label_subselectors)
        if label_text and _norm_ci(label_text) == target_sel:
            return True

        lines = [_norm_ci(ln) for ln in el.inner_text().splitlines() if _norm_ci(ln)]
        if lines and lines[0] == target_sel:
            return True
        if target_sel in lines:
            return True
        return False

    def _selection_not_found_meta(self) -> Optional[dict[str, Any]]:
        """Optional redacted diagnostics attached to selection_not_found audit steps."""
        return None

    def _selection_miss_reason(self) -> str:
        """Why the exact pick is missing, as one stable code of the outcome taxonomy."""
        return "selection_not_found"

    def _find_selection_candidates(
        self,
        *,
        market: str,
        selection: str,
        selection_id: Optional[str] = None,
        market_id: Optional[str] = None,
        event_name: Optional[str] = None,
    ) -> tuple[Optional[str], list[BrowserElement]]:
        del event_name
        if selection_id:
            safe_id = selection_id.replace("\\", "\\\\").replace('"', '\\"')
            for id_sel in (
                f'button[data-id="{safe_id}"]',
                f'[data-selection-id="{safe_id}"]',
            ):
                matches = [
                    el
                    for el in self._driver.query_all(id_sel)
                    if el.is_visible() and not _is_unsafe_control(el)
                ]
                if matches:
                    return id_sel, matches

        target_mkt = _norm_ci(market)
        if target_mkt and self._selectors.market_container_selectors:
            for mkt_sel in self._selectors.market_container_selectors:
                containers = self._driver.query_all(mkt_sel)
                if not containers:
                    continue
                scoped_matches: list[BrowserElement] = []
                used_sel: Optional[str] = None
                for container in containers:
                    if not container.is_visible():
                        continue
                    heading = _first_element_text(container, self._selectors.market_heading_subselectors)
                    attr_mkt = container.get_attribute("data-market") or container.get_attribute("data-market-name")
                    if _norm_ci(heading) != target_mkt and _norm_ci(attr_mkt) != target_mkt:
                        continue
                    for cand_sel in self._selectors.selection_candidates:
                        els = container.query_all(cand_sel)
                        if not els:
                            continue
                        for el in els:
                            if not el.is_visible() or _is_unsafe_control(el):
                                continue
                            if self._selection_matches_target(
                                el,
                                market=market,
                                selection=selection,
                                selection_id=selection_id,
                                market_id=market_id,
                            ):
                                scoped_matches.append(el)
                                used_sel = f"{mkt_sel} {cand_sel}"
                        break
                if scoped_matches:
                    return used_sel, scoped_matches

        for cand_sel in self._selectors.selection_candidates:
            matches = []
            for el in self._driver.query_all(cand_sel):
                if not el.is_visible() or _is_unsafe_control(el):
                    continue
                if self._selection_matches_target(
                    el,
                    market=market,
                    selection=selection,
                    selection_id=selection_id,
                    market_id=market_id,
                ):
                    matches.append(el)
            if matches:
                return cand_sel, matches
        return None, []

    def _read_candidate_odds(self, el: BrowserElement) -> Optional[Decimal]:
        sub_txt = _first_element_text(el, self._selectors.selection_odds_subselectors)
        if sub_txt:
            parsed = parse_odds_decimal(sub_txt)
            if parsed is not None:
                return parsed
        attr_odds = el.get_attribute("data-odds")
        if attr_odds:
            parsed = parse_odds_decimal(attr_odds)
            if parsed is not None:
                return parsed
        return _extract_odds_from_text(el.inner_text())

    def _pick_matches_request(self, el, *, market, selection, market_id, selection_id, event_name) -> bool:
        """Source-specific checks may veto the same candidate, never choose a replacement."""
        if type(el) is ActiveCdpElement:
            attrs, text = _control_snapshot(el, ("data-selection-id", "data-market-id", "data-suspended",
                                                 "disabled", "aria-disabled"))
            return (
                bool(selection_id and selection_id.strip())
                and attrs["data-selection-id"] in (None, selection_id)
                and (not market_id or attrs["data-market-id"] in (None, market_id))
                and (attrs["data-suspended"] or "").strip().lower() != "true"
                and attrs["disabled"] is None and (attrs["aria-disabled"] or "").strip().lower() != "true"
                and not _unsafe_control_values(attrs, text)
            )
        return (
            bool(selection_id and selection_id.strip())
            and el.get_attribute("data-selection-id") in (None, selection_id)
            and (not market_id or el.get_attribute("data-market-id") in (None, market_id))
            and (el.get_attribute("data-suspended") or "").strip().lower() != "true"
            and el.is_enabled() and not _is_unsafe_control(el)
        )

    def _leg_labels_match(self, leg_info, *, market, selection, event_name) -> bool:
        # Labels can veto native IDs, never supply them. Composite labels belong to the parser.
        event = _norm_ci(leg_info.get("match_text"))
        title = _norm_ci(leg_info.get("market_text"))
        choice = _norm_ci(leg_info.get("selection_text"))
        if event and event_name and event != _norm_ci(event_name):
            return False
        if title:
            return title == _norm_ci(market) and choice == _norm_ci(selection)
        # A native verifier can bind a displayed alias to a different request code.
        if type(self)._verify_betslip_leg_matches is not BaseBrowserExecutionAdapter._verify_betslip_leg_matches:
            return True
        return not choice or choice in (
            _norm_ci(selection), _norm_ci(f"{market}: {selection}"), _norm_ci(f"{market} : {selection}")
        )

    def _verify_betslip_leg_matches(
        self,
        leg_info: Mapping[str, Any],
        *,
        selection: str,
        selection_id: Optional[str],
    ) -> bool:
        return bool(selection_id and selection_id.strip() and leg_info.get("selection_id") == selection_id)

    def _leg_identity(self, el, info, *, market, selection, market_id, selection_id):
        """Freeze only identifiers and scoped labels. Odds, times and payouts are not identity."""
        if (info.get("identity_conflict") or not selection_id or not selection_id.strip()
                or info.get("selection_id") != selection_id
                or not self._verify_betslip_leg_matches(info, selection=selection, selection_id=selection_id)):
            return None
        attrs = _native_ids(el)
        if attrs is None:
            return None
        ids = (info.get("event_id"), info.get("market_id"), info["selection_id"])
        for (own, child), parsed in zip(attrs, ids):
            if parsed is not None and (not isinstance(parsed, str) or not parsed.strip()
                                       or (own or child) not in (None, parsed)):
                return None
        if market_id and (ids[1] or attrs[1][0] or attrs[1][1]) not in (None, market_id):
            return None
        labels = tuple(_norm_ci(info.get(k)) for k in ("match_text", "market_text", "selection_text"))
        return _LegIdentity((market, selection, market_id, selection_id), ids[0] or attrs[0][0] or attrs[0][1],
                            (attrs, ids), labels)

    @staticmethod
    def _closed_leg_reason(info, suspended: str) -> str:
        """``suspended`` also means "row not verified". Only the page's own flag is a market move, the rest is our failure."""
        return suspended if info.get("offer_suspended") else "betslip_leg_unverified"

    def _is_requested_leg(self, info, *, market, selection, market_id, selection_id, event_name) -> bool:
        """Labels of the leg our click produced, suspended or not."""
        teams = re.split(r" (?:-|–|—|vs\.?) ", _norm_ci(event_name))
        text = _norm_ci(info.get("raw_text"))
        return (len(teams) == 2 and all(t and t in text for t in teams)
                and self._leg_labels_match(info, market=market, selection=selection, event_name=event_name))

    def _mark_leg(self, el, info, event_id, **request) -> Optional[_LegMark]:
        """Durable ownership of the single new leg, or None when anything says it is not the pick we clicked."""
        key = _leg_key(el, info)
        if key is None or not self._is_requested_leg(info, **request):
            return None
        for present, wanted in zip(json.loads(key)[0], (event_id, request["market_id"], request["selection_id"])):
            if wanted and any(value not in (None, wanted) for value in present):
                return None
        lines = _slip_lines(info.get("raw_text"))
        return _LegMark(lines, key) if len(lines) >= 2 else None

    def _same_leg(self, el, info, identity) -> bool:
        if not identity or info["suspended"]:
            return False
        market, selection, market_id, selection_id = identity.request
        return self._leg_identity(el, info, market=market, selection=selection,
                                  market_id=market_id, selection_id=selection_id) == identity

    def _still_valid(self, identity, min_odds, *, observed_odds=None) -> bool:
        rows = self._betslip_leg_elements()
        if len(rows) != 1:
            return False
        info = self._read_betslip_leg_info(rows[0])
        return (self._same_leg(rows[0], info, identity)
                and info["live_odds"] is not None and info["live_odds"] >= min_odds
                and (observed_odds is None or info["live_odds"] == observed_odds))

    def _final_slip_matches(self, identity, stake_cents, odds, payout_cents) -> bool:
        # A fresh read-only observation after scroll, never a fallback for failed fill proof.
        selector, field, error = self._locate_stake_input()
        if error or field is None or not self._stake_field_matches(field, selector):
            return False
        if parse_eur_cents(field.input_value()) != stake_cents:
            return False
        payout = self._read_betslip_payout_cents()
        if payout is None or payout <= stake_cents or (payout_cents is not None and payout != payout_cents):
            return False
        bounds = _expected_payout_bounds_cents(stake_cents, odds)
        return (min(abs(payout - amount) for amount in bounds) <= 2
                and self._still_valid(identity, odds, observed_odds=odds)
                and (not self._payout_may_blur or self.check_session_health(record_audit=False).healthy))

    def _submit_label_matches(self, label: str, stake_cents: int, *, dry_run_only: bool = False) -> bool:
        if not self._submit_label_shows_stake:
            return True
        text = _norm_text(label)
        amount = _SUBMIT_AMOUNT_RE.fullmatch(text)
        if (amount is None and dry_run_only is True and self._dry_submit_amount_re is not None
                and os.environ.get(PHASE_B_LIVE_EXECUTION_ENV) == "0"
                and self._pilot_guard.allow_live_submit is False):
            amount = self._dry_submit_amount_re.fullmatch(text)
        return amount is not None and parse_eur_cents(amount[1]) == stake_cents

    def _submit_amount_shown(self, button: BrowserElement, stake_cents: int, *, dry_run_only: bool) -> bool:
        """The button repaints shortly after the stake is filled. Checked on both legs before the first submit."""
        if not self._submit_label_shows_stake:
            return True
        for attempt in range(6):
            if self._submit_label_matches(button.inner_text(), stake_cents, dry_run_only=dry_run_only):
                return True
            if attempt < 5:
                self._driver.wait_ms(50)
        return False

    def _odds_policy(self) -> Optional[str]:
        """The slip's odds-change choice; ``""`` is unreadable, ``None`` a book where we found no such choice."""
        return None

    @staticmethod
    def _prepared_identity(prepared):
        identity = prepared._leg_identity
        expected = (prepared.market, prepared.selection, prepared.market_id, prepared.selection_id)
        return identity if isinstance(identity, _LegIdentity) and identity.request == expected else None

    @staticmethod
    def _stake_field_attr_spec(selector: str) -> tuple[list[list[tuple[str, str]]], list[str]]:
        alternatives = [
            re.findall(r'\[([\w-]+)(?:="([^"]*)")?\]', alternative)
            for alternative in selector.split(",")
        ]
        attr_names: list[str] = list(_STAKE_FIELD_BASE_ATTRS)
        seen = set(attr_names)
        for attrs in alternatives:
            for k, _v in attrs:
                kl = k.lower()
                if kl not in seen:
                    seen.add(kl)
                    attr_names.append(kl)
        return alternatives, attr_names

    @staticmethod
    def _stake_field_snapshot_matches(snap: Any, alternatives: list[list[tuple[str, str]]]) -> bool:
        if not isinstance(snap, Mapping) or not isinstance(snap.get("attrs"), Mapping):
            return False
        raw_attrs = {str(k).lower(): v for k, v in snap["attrs"].items()}

        def _attr(name: str) -> Optional[str]:
            val = raw_attrs.get(name.lower())
            return None if val is None else str(val)

        if _attr("data-harness-trap") is not None or _attr("data-unsafe-action") is not None:
            return False
        el_type = (_attr("type") or "").strip().lower()
        if el_type == "submit":
            return False
        aria = _norm_text(_attr("aria-label"))
        txt = _norm_text(str(snap.get("inner_text") or ""))
        if aria and _SUBMIT_TRAP_LABEL_RE.fullmatch(aria):
            return False
        if txt and _SUBMIT_TRAP_LABEL_RE.fullmatch(txt):
            return False
        if (
            _attr("readonly") is not None
            or (_attr("type") or "text").lower() not in ("text", "number", "tel")
            or (_attr("autocomplete") or "").lower() not in ("", "off")
            or _SENSITIVE_FIELD_RE.search(
                " ".join(
                    _attr(k) or ""
                    for k in ("id", "name", "aria-label", "placeholder", "title", "data-test", "data-atid")
                )
            )
        ):
            return False
        for attrs in alternatives:
            if attrs and all((_attr(k) is not None if not v else _attr(k) == v) for k, v in attrs):
                return True
        return False

    @staticmethod
    def _stake_field_matches(el, selector) -> bool:
        # Check the resolved field itself, not another lookup that might find a replacement.
        if not selector:
            return False
        if isinstance(el, ActiveCdpElement):
            alternatives, attr_names = BaseBrowserExecutionAdapter._stake_field_attr_spec(selector)
            try:
                snap = el._call_on_remote(_CDP_STAKE_FIELD_SNAPSHOT_JS, [{"value": attr_names}])
            except BrowserDriverError:
                return False
            return BaseBrowserExecutionAdapter._stake_field_snapshot_matches(snap, alternatives)

        if (_is_unsafe_control(el) or el.get_attribute("readonly") is not None
                or (el.get_attribute("type") or "text").lower() not in ("text", "number", "tel")
                or (el.get_attribute("autocomplete") or "").lower() not in ("", "off")
                or _SENSITIVE_FIELD_RE.search(" ".join(
                    el.get_attribute(k) or "" for k in ("id", "name", "aria-label", "placeholder", "title",
                                                        "data-test", "data-atid")))):
            return False
        for alternative in selector.split(","):
            attrs = re.findall(r'\[([\w-]+)(?:="([^"]*)")?\]', alternative)
            if attrs and all((el.get_attribute(k) is not None if not v else el.get_attribute(k) == v)
                             for k, v in attrs):
                return True
        return False

    # ------------------------------------------------------------------
    # 2. prepare_leg()
    # ------------------------------------------------------------------

    @_profile_prepare
    @_hit_proof_scope
    def prepare_leg(
        self,
        match_url: str,
        market: str,
        selection: str,
        stake_eur: int,
        min_acceptable_odds: Decimal | str | int,
        *,
        selection_id: Optional[str] = None,
        market_id: Optional[str] = None,
        event_name: Optional[str] = None,
        expected_odds: Optional[Decimal | str | int] = None,
        allow_balance_below_stake: bool = False,
        audit: Any = None,
        leg: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> PrepareLegResult:
        """Navigate, verify logged-in health, pick exact selection, fill whole-EUR stake, verify odds & payout."""
        self._last_owned_prepared = None
        now = self._now(now_ts)
        eff_audit = self._resolve_audit(audit)
        prep_start_mono = time.monotonic()
        stage_timings: dict[str, Any] = {
            "open_match_started_at": None,
            "open_match_done_ms": None,
            "check_login_ms": None,
            "select_and_odds_ms": None,
            "fill_stake_ms": None,
            "ready_for_submit_at": None,
            "total_prep_ms": None,
        }

        def _snapshot_timings(*, ready_at: Optional[float] = None) -> dict[str, Any]:
            out = dict(stage_timings)
            if ready_at is not None:
                out["ready_for_submit_at"] = round(float(ready_at), 6)
            out["total_prep_ms"] = round(max(0.0, (time.monotonic() - prep_start_mono) * 1000.0), 2)
            return out

        leg_mark: Optional[_LegMark] = None
        try:
            min_odds = coerce_exact_odds(min_acceptable_odds, "min_acceptable_odds")
        except (TypeError, ValueError) as exc:
            self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                outcome="invalid_min_odds",
                error_code=AnomalyCode.UNHANDLED_EXCEPTION.value,
                error=str(exc),
            )
            raise

        exp_odds: Optional[Decimal] = None
        if expected_odds is not None:
            exp_odds = coerce_exact_odds(expected_odds, "expected_odds")
        target_ref_odds = exp_odds if exp_odds is not None else min_odds

        valid_stake, stake_err = _validate_whole_euro_stake(stake_eur)
        if valid_stake is None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                expected_odds=target_ref_odds,
                outcome="invalid_stake",
                error=stake_err,
                meta={"raw_stake_type": type(stake_eur).__name__},
            )
            return PrepareLegResult(
                ready=False,
                status=AdapterPrepareStatus.INVALID_STAKE,
                bookmaker=self._bookmaker,
                match_url=str(match_url or ""),
                market=str(market or ""),
                selection=str(selection or ""),
                stake_eur=0,
                min_acceptable_odds=min_odds,
                prepared_at=now,
                selection_id=selection_id,
                market_id=market_id,
                anomaly_code=AnomalyCode.NONE,
                reason=stake_err or "invalid_stake",
                audit_step_seq=seq,
            )

        stake_cents = valid_stake * 100
        try:
            safe_url = assert_safe_http_url(match_url)
        except UnsafeNavigationUrlError as exc:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome="unsafe_url",
                error_code=AnomalyCode.UNHANDLED_EXCEPTION.value,
                error=str(exc),
            )
            return PrepareLegResult(
                ready=False,
                status=AdapterPrepareStatus.NAVIGATION_ERROR,
                bookmaker=self._bookmaker,
                match_url=sanitize_text(str(match_url or "")),
                market=str(market or ""),
                selection=str(selection or ""),
                stake_eur=valid_stake,
                min_acceptable_odds=min_odds,
                prepared_at=now,
                selection_id=selection_id,
                market_id=market_id,
                anomaly_code=AnomalyCode.UNHANDLED_EXCEPTION,
                reason=str(exc),
                audit_step_seq=seq,
            )

        def _fail(
            status: AdapterPrepareStatus,
            reason: str,
            *,
            anomaly: AnomalyCode = AnomalyCode.NONE,
            observed_odds: Optional[Decimal] = None,
            max_stake_cents: Optional[int] = None,
            payout_cents: Optional[int] = None,
            health: Optional[SessionHealthResult] = None,
            cap_banner: Optional[StakeCapBanner] = None,
            audit_seq: Optional[int] = None,
            leg_identity: Optional[_LegIdentity] = None,
            extra_meta: Optional[Mapping[str, Any]] = None,
        ) -> PrepareLegResult:
            merged_meta: dict[str, Any] = dict(extra_meta) if extra_meta else {}
            merged_meta["timings"] = _snapshot_timings(ready_at=None)
            res = PrepareLegResult(
                ready=False,
                status=status,
                bookmaker=self._bookmaker,
                match_url=safe_url,
                market=market,
                selection=selection,
                stake_eur=valid_stake,
                min_acceptable_odds=min_odds,
                prepared_at=self._now(now_ts),
                observed_odds=observed_odds,
                potential_payout_cents=payout_cents,
                max_stake_cents=max_stake_cents,
                selection_id=selection_id,
                market_id=market_id,
                betslip_verified=False,
                session_health=health,
                stake_cap_banner=cap_banner,
                anomaly_code=anomaly,
                reason=reason,
                audit_step_seq=audit_seq,
                _leg_identity=leg_identity,
                _leg_mark=leg_mark,
                metadata=merged_meta,
            )
            if (
                (res._leg_identity is not None or res._leg_mark is not None)
                and res.status not in (
                    AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                    AdapterPrepareStatus.SESSION_UNHEALTHY,
                    AdapterPrepareStatus.NAVIGATION_ERROR,
                )
            ):
                self._last_owned_prepared = res
            else:
                self._last_owned_prepared = None
            return res

        # 1. Navigate to match_url.
        self._audit_market = self._audit_market_selectors(market, market_id, selection_id)
        stage_timings["open_match_started_at"] = round(time.time(), 6)
        nav_t0 = time.monotonic()
        nav_resp = self._open_match(safe_url, market_id, selection_id)
        stage_timings["open_match_done_ms"] = round(max(0.0, (time.monotonic() - nav_t0) * 1000.0), 2)
        after_nav_png = (
            None
            if (self._minimal_prep_screenshots and not nav_resp.error_text)
            else self._safe_screenshot()
        )
        nav_dom = self._capture_dom_html(self._selectors.betslip_wrapper)
        nav_seq = self._record_audit(
            audit=eff_audit,
            leg=leg,
            state="PREPARE",
            action="open_match",
            expected_odds=target_ref_odds,
            stake_eur=valid_stake,
            outcome="ok" if not nav_resp.error_text else "navigation_error",
            error_code=None if not nav_resp.error_text else AnomalyCode.PROXY_ERROR.value,
            error=nav_resp.error_text or None,
            after_screenshot=after_nav_png,
            dom_snapshot=nav_dom,
            meta={"http_status": nav_resp.status, "duration_ms": stage_timings["open_match_done_ms"]},
        )
        if nav_resp.error_text:
            return _fail(
                AdapterPrepareStatus.NAVIGATION_ERROR,
                f"navigation_failed:{nav_resp.error_text}",
                anomaly=AnomalyCode.PROXY_ERROR,
                audit_seq=nav_seq,
            )

        # 2. Check logged-in session health (fail closed on logout/2FA/CAPTCHA/WAF).
        login_t0 = time.monotonic()
        health = self.check_session_health(
            response_meta=nav_resp.to_response_meta(),
            observed_at=self._now(now_ts),
            record_audit=True,
            state="PREPARE",
            audit=eff_audit,
            leg=leg,
        )
        stage_timings["check_login_ms"] = round(max(0.0, (time.monotonic() - login_t0) * 1000.0), 2)
        if not health.healthy:
            return _fail(
                AdapterPrepareStatus.SESSION_UNHEALTHY,
                f"session_unhealthy:{health.status.value}:{health.detail}",
                anomaly=health.anomaly_code,
                health=health,
                audit_seq=health.audit_step_seq,
            )

        if (
            health.balance_minor is not None
            and not allow_balance_below_stake
            and health.balance_minor < stake_cents
        ):
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome="insufficient_balance",
                error_code=AnomalyCode.INSUFFICIENT_BALANCE.value,
                error=f"balance below stake_cents={stake_cents}",
                after_screenshot=self._safe_screenshot(),
            )
            return _fail(
                AdapterPrepareStatus.INSUFFICIENT_BALANCE,
                "insufficient_balance",
                anomaly=AnomalyCode.INSUFFICIENT_BALANCE,
                health=health,
                audit_seq=seq,
            )

        # 3. Verify clean empty betslip BEFORE clicking selection.
        select_t0 = time.monotonic()
        is_empty, empty_reason = self._is_betslip_clean_empty()
        if not is_empty and not self._betslip_leg_elements():
            is_empty, empty_reason = self._wait_for_empty()  # The empty state can still be rendering.
        if not is_empty:
            # An unknown leg is never ours to remove. The caller clears its own leg by proof first.
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome="betslip_not_empty",
                error=empty_reason,
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return _fail(
                AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                empty_reason,
                health=health,
                audit_seq=seq,
            )

        # 4. Locate exact target selection (fail closed if missing, ambiguous, suspended, or odds dropped).
        sel_css, candidates = self._find_selection_candidates(
            market=market,
            selection=selection,
            selection_id=selection_id,
            market_id=market_id,
            event_name=event_name,
        )
        if len(candidates) == 0:
            if self._is_selection_locked(
                market=market,
                selection=selection,
                selection_id=selection_id,
                market_id=market_id,
            ):
                seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="PREPARE",
                    action="error",
                    selector=sel_css,
                    expected_odds=target_ref_odds,
                    stake_eur=valid_stake,
                    outcome="selection_suspended",
                    error=f"selection locked/suspended: market={market!r} selection={selection!r}",
                    after_screenshot=self._safe_screenshot(),
                    dom_snapshot=self._capture_dom_html(self._selectors.market_container_selectors),
                )
                return _fail(
                    AdapterPrepareStatus.SELECTION_SUSPENDED,
                    "selection_locked_or_suspended",
                    health=health,
                    audit_seq=seq,
                )
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                selector=sel_css,
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome="selection_not_found",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=f"selection not found: market={market!r} selection={selection!r}",
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.market_container_selectors),
                meta=self._selection_not_found_meta(),
            )
            return _fail(
                AdapterPrepareStatus.SELECTION_NOT_FOUND,
                self._selection_miss_reason(),
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                health=health,
                audit_seq=seq,
            )
        if len(candidates) > 1:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                selector=sel_css,
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome="selection_ambiguous",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=f"ambiguous selection matches: count={len(candidates)}",
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.market_container_selectors),
            )
            return _fail(
                AdapterPrepareStatus.SELECTION_AMBIGUOUS,
                f"selection_ambiguous:{len(candidates)}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                health=health,
                audit_seq=seq,
            )

        target_el = candidates[0]
        if (target_el.get_attribute("data-suspended") or "").strip().lower() == "true" or not target_el.is_enabled():
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                selector=sel_css,
                element_text=_norm_text(target_el.inner_text()),
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome="selection_suspended",
                error="selection is disabled or suspended",
                after_screenshot=self._safe_screenshot(),
            )
            return _fail(
                AdapterPrepareStatus.SELECTION_SUSPENDED,
                "selection_suspended",
                health=health,
                audit_seq=seq,
            )

        pre_click_odds = self._read_candidate_odds(target_el)
        if pre_click_odds is not None and pre_click_odds < min_odds:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="read_odds",
                selector=sel_css,
                element_text=_norm_text(target_el.inner_text()),
                expected_odds=min_odds,
                observed_odds=pre_click_odds,
                stake_eur=valid_stake,
                outcome="odds_dropped",
                error=f"offer_odds={pre_click_odds} < min_acceptable_odds={min_odds}",
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=target_el.outer_html(),
            )
            return _fail(
                AdapterPrepareStatus.ODDS_DROPPED,
                f"odds_dropped_before_click:{pre_click_odds}<{min_odds}",
                observed_odds=pre_click_odds,
                health=health,
                audit_seq=seq,
            )

        def pick_matches() -> bool:
            return self._pick_matches_request(target_el, market=market, selection=selection,
                                              market_id=market_id, selection_id=selection_id, event_name=event_name)

        pick_ids = _native_ids(target_el)
        if (not pick_ids or not pick_matches()
                or (pick_ids[2][1] is not None and pick_ids[2][1] != selection_id)
                or (market_id and pick_ids[1][1] not in (None, market_id))):
            return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "selection_identity_mismatch", health=health)
        pick_event_id = pick_ids[0][0] or pick_ids[0][1]
        pick_xy, pick_err = self._prepare_click_target(target_el)
        if (pick_err is not None
                and getattr(getattr(self, "_last_hit_error", None), "reason", None) == "target-changed"):
            dispose = getattr(target_el, "dispose_hit_proof", None)
            if callable(dispose):
                dispose()
            self._driver.wait_ms(150)
            fresh_sel_css, fresh_candidates = self._find_selection_candidates(
                market=market,
                selection=selection,
                selection_id=selection_id,
                market_id=market_id,
                event_name=event_name,
            )
            if len(fresh_candidates) > 1:
                seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="PREPARE",
                    action="error",
                    selector=fresh_sel_css,
                    expected_odds=target_ref_odds,
                    stake_eur=valid_stake,
                    outcome="selection_ambiguous",
                    error=f"selection ambiguous after target-changed retry: count={len(fresh_candidates)}",
                    after_screenshot=self._safe_screenshot(),
                )
                return _fail(
                    AdapterPrepareStatus.SELECTION_AMBIGUOUS,
                    f"selection_ambiguous:{len(fresh_candidates)}",
                    health=health,
                    audit_seq=seq,
                )
            if len(fresh_candidates) == 1:
                fresh_el = fresh_candidates[0]
                sel_css = fresh_sel_css
                if (fresh_el.get_attribute("data-suspended") or "").strip().lower() == "true" or not fresh_el.is_enabled():
                    seq = self._record_audit(
                        audit=eff_audit,
                        leg=leg,
                        state="PREPARE",
                        action="error",
                        selector=sel_css,
                        element_text=_norm_text(fresh_el.inner_text()),
                        expected_odds=target_ref_odds,
                        stake_eur=valid_stake,
                        outcome="selection_suspended",
                        error="selection is disabled or suspended",
                        after_screenshot=self._safe_screenshot(),
                    )
                    return _fail(
                        AdapterPrepareStatus.SELECTION_SUSPENDED,
                        "selection_suspended",
                        health=health,
                        audit_seq=seq,
                    )
                fresh_odds = self._read_candidate_odds(fresh_el)
                if fresh_odds is not None and fresh_odds < min_odds:
                    seq = self._record_audit(
                        audit=eff_audit,
                        leg=leg,
                        state="PREPARE",
                        action="read_odds",
                        selector=sel_css,
                        element_text=_norm_text(fresh_el.inner_text()),
                        expected_odds=min_odds,
                        observed_odds=fresh_odds,
                        stake_eur=valid_stake,
                        outcome="odds_dropped",
                        error=f"offer_odds={fresh_odds} < min_acceptable_odds={min_odds}",
                        after_screenshot=self._safe_screenshot(),
                        dom_snapshot=fresh_el.outer_html(),
                    )
                    return _fail(
                        AdapterPrepareStatus.ODDS_DROPPED,
                        f"odds_dropped_before_click:{fresh_odds}<{min_odds}",
                        observed_odds=fresh_odds,
                        health=health,
                        audit_seq=seq,
                    )
                fresh_pick_ids = _native_ids(fresh_el)
                if (not fresh_pick_ids
                        or not self._pick_matches_request(
                            fresh_el,
                            market=market,
                            selection=selection,
                            market_id=market_id,
                            selection_id=selection_id,
                            event_name=event_name,
                        )
                        or (fresh_pick_ids[2][1] is not None and fresh_pick_ids[2][1] != selection_id)
                        or (market_id and fresh_pick_ids[1][1] not in (None, market_id))):
                    return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "selection_identity_mismatch", health=health)
                target_el = fresh_el
                pick_ids = fresh_pick_ids
                pick_event_id = fresh_pick_ids[0][0] or fresh_pick_ids[0][1]
                pre_click_odds = fresh_odds
                pick_xy, pick_err = self._prepare_click_target(target_el)
        if pick_err is not None or pick_xy is None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="click_selection",
                selector=sel_css,
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome="hit_target_blocked" if (pick_err or "").startswith("hit_target_blocked") else "selection_unclickable",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=pick_err,
                after_screenshot=self._safe_screenshot(),
                meta=self._occlusion_meta(selector=sel_css),
            )
            return _fail(
                AdapterPrepareStatus.SELECTION_NOT_FOUND,
                f"selection_unclickable:{pick_err}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                health=health,
                audit_seq=seq,
            )
        pick_text = _norm_text(target_el.inner_text())
        before_pick_png = None if self._minimal_prep_screenshots else self._safe_screenshot()
        if not pick_matches() or _native_ids(target_el) != pick_ids:
            return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "selection_changed_before_click", health=health)
        final_pick_odds = self._read_candidate_odds(target_el)
        if final_pick_odds is None or final_pick_odds < min_odds:
            return _fail(AdapterPrepareStatus.ODDS_DROPPED, "selection_odds_unverified_before_click",
                         observed_odds=final_pick_odds, health=health)
        # The slip was just proved empty, so an older record vouches for nothing. Ownership starts only
        # with the leg we observe: a failed click or a crash in between leaves none.
        if self._pick_journal is not None:
            self._pick_journal(None)
        try:
            target_el.click()
        except BrowserDriverError as exc:
            outcome, meta, reason = self._input_failure(exc, selector=sel_css)
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="click_selection",
                selector=sel_css,
                element_text=pick_text,
                click_xy=pick_xy,
                expected_odds=target_ref_odds,
                stake_eur=valid_stake,
                outcome=outcome,
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=sanitize_text(str(exc)),
                before_screenshot=before_pick_png,
                after_screenshot=self._safe_screenshot(),
                meta=meta,
            )
            return _fail(
                AdapterPrepareStatus.SELECTION_NOT_FOUND,
                f"selection_click_failed:{reason}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                health=health,
                audit_seq=seq,
            )

        deadline = time.monotonic() + self._action_timeout_s
        legs: list[BrowserElement] = []
        while time.monotonic() < deadline:
            legs = self._betslip_leg_elements()
            if legs:
                break
            self._driver.wait_ms(int(self._poll_interval_s * 1000))

        after_pick_png = self._safe_screenshot()
        betslip_dom = self._capture_dom_html(self._selectors.betslip_wrapper)
        pick_seq = self._record_audit(
            audit=eff_audit,
            leg=leg,
            state="PREPARE",
            action="click_selection",
            selector=sel_css,
            element_text=pick_text,
            click_xy=pick_xy,
            expected_odds=min_odds,
            observed_odds=pre_click_odds,
            stake_eur=valid_stake,
            outcome="ok" if len(legs) == 1 else f"unexpected_leg_count:{len(legs)}",
            error=None if len(legs) == 1 else f"expected 1 betslip leg after click, got {len(legs)}",
            before_screenshot=before_pick_png,
            after_screenshot=after_pick_png,
            dom_snapshot=betslip_dom,
            mark_click=True,
            marker_source="after" if self._minimal_prep_screenshots else "before",
        )

        # Re-check session health after click (in case click triggered login modal / 2FA / WAF).
        post_pick_health = self.check_session_health(
            observed_at=self._now(now_ts),
            record_audit=False,
            state="PREPARE",
            audit=eff_audit,
            leg=leg,
        )
        if not post_pick_health.healthy:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="check_login",
                outcome=post_pick_health.status.value,
                error_code=post_pick_health.anomaly_code.value,
                error=post_pick_health.detail,
                after_screenshot=self._safe_screenshot(),
            )
            return _fail(
                AdapterPrepareStatus.SESSION_UNHEALTHY,
                f"post_pick_session_unhealthy:{post_pick_health.status.value}:{post_pick_health.detail}",
                anomaly=post_pick_health.anomaly_code,
                health=post_pick_health,
                audit_seq=seq,
            )

        # Re-query betslip legs after post_pick_health / DOM capture so SPA hydration
        # (e.g. Vue replacing an optimistic betslip leg node) or CDP nodeId invalidation
        # cannot leave legs[0] pointing at a detached node.
        legs = self._betslip_leg_elements()
        if len(legs) != 1:
            return _fail(
                AdapterPrepareStatus.SELECTION_NOT_FOUND if len(legs) == 0 else AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                f"unexpected_betslip_leg_count:{len(legs)}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING if len(legs) == 0 else AnomalyCode.NONE,
                health=post_pick_health,
                audit_seq=pick_seq,
            )

        # 5. Read & validate betslip leg, live odds, and pre-stake cap banner.
        leg_info = self._read_betslip_leg_info(legs[0])
        read_odds_retried = False
        if leg_info["live_odds"] is None and not leg_info["suspended"]:
            for _ in range(2):
                read_odds_retried = True
                self._driver.wait_ms(100)
                legs = self._betslip_leg_elements()
                if len(legs) != 1:
                    return _fail(
                        AdapterPrepareStatus.SELECTION_NOT_FOUND if len(legs) == 0 else AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                        f"unexpected_betslip_leg_count:{len(legs)}",
                        anomaly=AnomalyCode.DOM_SELECTOR_MISSING if len(legs) == 0 else AnomalyCode.NONE,
                        health=post_pick_health,
                        audit_seq=pick_seq,
                    )
                leg_info = self._read_betslip_leg_info(legs[0])
                if leg_info["live_odds"] is not None or leg_info["suspended"]:
                    break
        leg_mark = self._mark_leg(legs[0], leg_info, pick_event_id, market=market, selection=selection,
                                  market_id=market_id, selection_id=selection_id, event_name=event_name)
        if self._pick_journal is not None:
            self._pick_journal(leg_mark)
        observed_odds: Optional[Decimal] = leg_info["live_odds"]
        odds_ok = observed_odds is not None and observed_odds >= min_odds and not leg_info["suspended"]
        read_odds_dom = (
            self._capture_dom_html(self._selectors.betslip_wrapper)
            if (not odds_ok or read_odds_retried)
            else betslip_dom
        )
        odds_seq = self._record_audit(
            audit=eff_audit,
            leg=leg,
            state="PREPARE",
            action="read_odds",
            selector=self._selectors.betslip_odds[0] if self._selectors.betslip_odds else None,
            element_text=leg_info["selection_text"] or leg_info["full_text"],
            expected_odds=min_odds,
            observed_odds=observed_odds,
            stake_eur=valid_stake,
            outcome="ok" if odds_ok else "odds_check_failed",
            dom_snapshot=read_odds_dom,
        )
        if leg_info["suspended"]:
            return _fail(
                AdapterPrepareStatus.SELECTION_SUSPENDED,
                self._closed_leg_reason(leg_info, "betslip_selection_suspended"),
                observed_odds=observed_odds,
                health=post_pick_health,
                audit_seq=odds_seq,
            )
        identity = self._leg_identity(legs[0], leg_info, market=market, selection=selection,
                                      market_id=market_id, selection_id=selection_id)
        if (not identity or (pick_event_id and identity.event_id not in (None, pick_event_id))
                or not self._leg_labels_match(leg_info, market=market, selection=selection, event_name=event_name)):
            owned_identity = (
                identity
                if (identity and (not pick_event_id or identity.event_id in (None, pick_event_id)))
                else None
            )
            return _fail(
                AdapterPrepareStatus.SELECTION_AMBIGUOUS,
                "betslip_leg_selection_mismatch",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=post_pick_health,
                audit_seq=odds_seq,
                leg_identity=owned_identity,
            )
        if observed_odds is None:
            return _fail(
                AdapterPrepareStatus.ERROR,
                "betslip_live_odds_missing",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                health=post_pick_health,
                audit_seq=odds_seq,
                leg_identity=identity,
            )
        if observed_odds < min_odds:
            return _fail(
                AdapterPrepareStatus.ODDS_DROPPED,
                f"odds_dropped:{observed_odds}<{min_odds}",
                observed_odds=observed_odds,
                health=post_pick_health,
                audit_seq=odds_seq,
                leg_identity=identity,
            )

        pre_cap = self._scan_stake_cap_banner()
        if pre_cap.detected and (
            pre_cap.offered_max_stake_cents is None or pre_cap.offered_max_stake_cents < stake_cents
        ):
            return _fail(
                AdapterPrepareStatus.STAKE_CAPPED,
                f"stake_cap_banner:{pre_cap.offered_max_stake_cents}<{stake_cents}",
                observed_odds=observed_odds,
                max_stake_cents=pre_cap.offered_max_stake_cents,
                health=post_pick_health,
                cap_banner=pre_cap,
                audit_seq=odds_seq,
                leg_identity=identity,
            )

        stage_timings["select_and_odds_ms"] = round(max(0.0, (time.monotonic() - select_t0) * 1000.0), 2)

        # 6. Locate stake input, fill whole-euro stake, verify readback.
        stake_t0 = time.monotonic()
        stake_sel, stake_el, stake_loc_err = self._locate_stake_input()
        if stake_el is None or stake_loc_err is not None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                selector=stake_sel,
                expected_odds=min_odds,
                observed_odds=observed_odds,
                stake_eur=valid_stake,
                outcome="stake_input_unavailable",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=stake_loc_err,
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return _fail(
                AdapterPrepareStatus.ERROR,
                stake_loc_err or "stake_input_unavailable",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=post_pick_health,
                audit_seq=seq,
                leg_identity=identity,
            )

        if not self._stake_field_matches(stake_el, stake_sel):
            return _fail(AdapterPrepareStatus.ERROR, "stake_input_identity_mismatch", health=post_pick_health,
                         leg_identity=identity)
        stake_xy, stake_xy_err = self._prepare_click_target(stake_el)
        if stake_xy_err is not None or stake_xy is None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="fill_stake",
                selector=stake_sel,
                expected_odds=min_odds,
                observed_odds=observed_odds,
                stake_eur=valid_stake,
                outcome="hit_target_blocked" if (stake_xy_err or "").startswith("hit_target_blocked") else "stake_input_unclickable",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=stake_xy_err,
                after_screenshot=self._safe_screenshot(),
                meta=self._occlusion_meta(selector=stake_sel),
            )
            return _fail(
                AdapterPrepareStatus.ERROR,
                f"stake_input_unclickable:{stake_xy_err}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=post_pick_health,
                audit_seq=seq,
                leg_identity=identity,
            )

        before_stake_png = None if self._minimal_prep_screenshots else self._safe_screenshot()
        if not self._still_valid(identity, min_odds) or not self._stake_field_matches(stake_el, stake_sel):
            return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "identity_changed_before_stake",
                         health=post_pick_health)
        try:
            stake_el.fill(str(valid_stake))
        except BrowserDriverError as exc:
            outcome, meta, reason = self._input_failure(exc, selector=stake_sel)
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="fill_stake",
                selector=stake_sel,
                click_xy=stake_xy,
                expected_odds=min_odds,
                observed_odds=observed_odds,
                stake_eur=valid_stake,
                outcome=outcome,
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=sanitize_text(str(exc)),
                before_screenshot=before_stake_png,
                after_screenshot=self._safe_screenshot(),
                meta=meta,
            )
            return _fail(
                AdapterPrepareStatus.ERROR,
                f"stake_fill_failed:{reason}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=post_pick_health,
                audit_seq=seq,
                leg_identity=identity,
            )
        fill_deadline = time.monotonic() + 0.350
        waited_fill_ms = 0
        while True:
            if not self._stake_field_matches(stake_el, stake_sel):
                readback_raw = ""
                readback_cents = None
                break
            readback_raw = stake_el.input_value()
            readback_cents = parse_eur_cents(readback_raw)
            if readback_cents == stake_cents or time.monotonic() >= fill_deadline or waited_fill_ms >= 350:
                break
            step_ms = min(25, 350 - waited_fill_ms)
            self._driver.wait_ms(step_ms)
            waited_fill_ms += step_ms
        after_stake_png = self._safe_screenshot()
        after_stake_dom = self._capture_dom_html(self._selectors.betslip_wrapper)
        fill_ok = readback_cents == stake_cents
        fill_seq = self._record_audit(
            audit=eff_audit,
            leg=leg,
            state="PREPARE",
            action="fill_stake",
            selector=stake_sel,
            element_text=readback_raw,
            click_xy=stake_xy,
            expected_odds=min_odds,
            observed_odds=observed_odds,
            stake_eur=valid_stake,
            outcome="ok" if fill_ok else "stake_readback_mismatch",
            error=None if fill_ok else f"stake_readback={readback_raw!r} (cents={readback_cents}) != {stake_cents}",
            before_screenshot=before_stake_png,
            after_screenshot=after_stake_png,
            dom_snapshot=after_stake_dom,
            mark_click=True,
            marker_source="after" if self._minimal_prep_screenshots else "before",
        )
        if not fill_ok:
            return _fail(
                AdapterPrepareStatus.ERROR,
                f"stake_readback_mismatch:{readback_cents}!={stake_cents}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=post_pick_health,
                audit_seq=fill_seq,
                leg_identity=identity,
            )

        # 7. Post-fill verification: cap banner, live odds, potential payout, submit button readiness.
        post_cap = self._scan_stake_cap_banner()
        if post_cap.detected and (
            post_cap.offered_max_stake_cents is None or post_cap.offered_max_stake_cents < stake_cents
        ):
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="error",
                selector=post_cap.selector_used,
                element_text=post_cap.raw_text,
                expected_odds=min_odds,
                observed_odds=observed_odds,
                stake_eur=valid_stake,
                outcome="stake_capped",
                error=f"max_stake_cents={post_cap.offered_max_stake_cents} < requested={stake_cents}",
                after_screenshot=after_stake_png,
                dom_snapshot=after_stake_dom,
            )
            return _fail(
                AdapterPrepareStatus.STAKE_CAPPED,
                f"stake_capped:{post_cap.offered_max_stake_cents}<{stake_cents}",
                observed_odds=observed_odds,
                max_stake_cents=post_cap.offered_max_stake_cents,
                health=post_pick_health,
                cap_banner=post_cap,
                audit_seq=seq,
                leg_identity=identity,
            )

        fresh_legs = self._betslip_leg_elements()
        if len(fresh_legs) != 1:
            return _fail(
                AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                f"betslip_leg_count_changed:{len(fresh_legs)}",
                health=post_pick_health,
                audit_seq=fill_seq,
            )
        fresh_info = self._read_betslip_leg_info(fresh_legs[0])
        fresh_odds = fresh_info["live_odds"]
        if fresh_info["suspended"]:
            return _fail(
                AdapterPrepareStatus.SELECTION_SUSPENDED,
                self._closed_leg_reason(fresh_info, "selection_suspended_after_stake"),
                observed_odds=fresh_odds,
                health=post_pick_health,
                audit_seq=fill_seq,
            )
        if not self._same_leg(fresh_legs[0], fresh_info, identity):
            return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "betslip_leg_changed_after_stake",
                         health=post_pick_health, audit_seq=fill_seq)
        if fresh_odds is None or fresh_odds < min_odds:
            return _fail(
                AdapterPrepareStatus.ODDS_DROPPED,
                f"odds_dropped_after_stake:{fresh_odds}<{min_odds}",
                observed_odds=fresh_odds,
                health=post_pick_health,
                audit_seq=fill_seq,
                leg_identity=identity,
            )

        payout_cents = self._read_betslip_payout_cents()
        floor_pay, round_pay = _expected_payout_bounds_cents(stake_cents, fresh_odds)
        if not _payout_matches_expected(payout_cents, stake_cents, floor_pay, round_pay):
            payout_cents = self._retry_betslip_payout_recalc(
                stake_el=stake_el,
                stake_sel=stake_sel,
                stake_cents=stake_cents,
                floor_pay=floor_pay,
                round_pay=round_pay,
                initial_payout=payout_cents,
            )
        if payout_cents is None:
            return _fail(
                AdapterPrepareStatus.PAYOUT_MISMATCH,
                "potential_payout_missing",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=fresh_odds,
                health=post_pick_health,
                cap_banner=post_cap if post_cap.detected else None,
                audit_seq=fill_seq,
                leg_identity=identity,
            )
        if not _payout_matches_expected(payout_cents, stake_cents, floor_pay, round_pay):
            return _fail(
                AdapterPrepareStatus.PAYOUT_MISMATCH,
                f"potential_payout_mismatch:observed={payout_cents},expected~={round_pay}",
                observed_odds=fresh_odds,
                payout_cents=payout_cents,
                health=post_pick_health,
                cap_banner=post_cap if post_cap.detected else None,
                audit_seq=fill_seq,
                leg_identity=identity,
            )

        step7_snap: Optional[dict[str, Any]] = None
        step7_stake_alts: list[list[tuple[str, str]]] = []
        final_slip_unpatched = (
            type(self)._final_slip_matches is BaseBrowserExecutionAdapter._final_slip_matches
            and "_final_slip_matches" not in self.__dict__
            and type(self)._stake_field_matches is BaseBrowserExecutionAdapter._stake_field_matches
            and "_stake_field_matches" not in self.__dict__
        )
        if (
            final_slip_unpatched
            # A post-blur DOM signature cannot attest the pre-blur pick or React ticket.
            and not self._payout_may_blur
            and stake_sel
            and isinstance(self._driver, ActiveCdpPageDriver)
            and isinstance(stake_el, ActiveCdpElement)
            and isinstance(fresh_legs[0], ActiveCdpElement)
        ):
            step7_stake_alts, step7_attr_names = self._stake_field_attr_spec(stake_sel)
            try:
                raw_snap = stake_el._call_on_remote(
                    _CDP_STEP7_SNAPSHOT_JS,
                    [{
                        "value": {
                            "wrapper_sels": list(self._selectors.betslip_wrapper),
                            "leg_sels": list(self._selectors.betslip_leg),
                            "attr_names": step7_attr_names,
                        }
                    }],
                )
            except Exception:
                raw_snap = None
            if (
                isinstance(raw_snap, Mapping)
                and isinstance(raw_snap.get("wrapper_text"), str)
                and raw_snap["wrapper_text"]
                and raw_snap.get("leg_count") == 1
                and isinstance(raw_snap.get("leg_sel"), str)
                and raw_snap["leg_sel"]
                and isinstance(raw_snap.get("leg_sig"), str)
            ):
                step7_snap = {
                    "wrapper_text": raw_snap["wrapper_text"],
                    "leg_sel": raw_snap["leg_sel"],
                    "leg_count": 1,
                    "leg_sig": raw_snap["leg_sig"],
                    "attr_names": step7_attr_names,
                }

        sub_sel, sub_btn, sub_err = self._locate_submit_button()
        if sub_btn is None or sub_err is not None:
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                sub_err or "submit_button_unavailable",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=fresh_odds,
                payout_cents=payout_cents,
                health=post_pick_health,
                cap_banner=post_cap if post_cap.detected else None,
                audit_seq=fill_seq,
                leg_identity=identity,
            )
        # The broker supplies this override only for a rehearsal. Bind it to this
        # result, never to the adapter (the same tab can serve another attempt).
        dry_run_only = allow_balance_below_stake is True and self._dry_submit_amount_re is not None
        if not self._submit_amount_shown(sub_btn, stake_cents, dry_run_only=dry_run_only):
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                "submit_amount_mismatch",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=fresh_odds,
                payout_cents=payout_cents,
                health=post_pick_health,
                audit_seq=fill_seq,
                leg_identity=identity,
            )
        sub_xy, sub_xy_err = self._prepare_click_target(sub_btn)
        if sub_xy_err is not None or sub_xy is None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PREPARE",
                action="pre_submit_check",
                selector=sub_sel,
                expected_odds=min_odds,
                observed_odds=fresh_odds,
                stake_eur=valid_stake,
                outcome="hit_target_blocked" if (sub_xy_err or "").startswith("hit_target_blocked") else "submit_unavailable",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=sub_xy_err,
                after_screenshot=self._safe_screenshot(),
                meta=self._occlusion_meta(selector=sub_sel),
            )
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                f"submit_button_unclickable:{sub_xy_err}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=fresh_odds,
                payout_cents=payout_cents,
                health=post_pick_health,
                audit_seq=seq,
                leg_identity=identity,
            )

        final_ok = False
        final_slip_unpatched_now = (
            type(self)._final_slip_matches is BaseBrowserExecutionAdapter._final_slip_matches
            and "_final_slip_matches" not in self.__dict__
            and type(self)._stake_field_matches is BaseBrowserExecutionAdapter._stake_field_matches
            and "_stake_field_matches" not in self.__dict__
        )
        if (
            final_slip_unpatched_now
            and not self._last_prepare_click_scrolled
            and step7_snap is not None
            and isinstance(self._driver, ActiveCdpPageDriver)
            and isinstance(stake_el, ActiveCdpElement)
        ):
            verify: Any = None
            try:
                verify = stake_el._call_on_remote(
                    _CDP_STEP7_FINAL_VERIFY_JS,
                    [{
                        "value": {
                            "wrapper_sels": list(self._selectors.betslip_wrapper),
                            "leg_sels": list(self._selectors.betslip_leg),
                            "attr_names": step7_snap["attr_names"],
                            "expected_wrapper_text": step7_snap["wrapper_text"],
                        }
                    }],
                )
            except Exception:
                verify = None
            if (
                isinstance(verify, Mapping)
                and verify.get("connected") is True
                and verify.get("visible") is True
                and verify.get("enabled") is True
                and str(verify.get("tag_name") or "").upper() == "INPUT"
                and verify.get("wrapper_found") is True
                and verify.get("wrapper_matches") is True
                and verify.get("leg_count") == 1
                and verify.get("leg_sel") == step7_snap["leg_sel"]
                and verify.get("leg_sig") == step7_snap["leg_sig"]
                and isinstance(verify.get("value"), str)
                and self._stake_field_snapshot_matches(verify, step7_stake_alts)
                and parse_eur_cents(verify["value"]) == stake_cents
            ):
                final_ok = True
        if not final_ok:
            final_ok = self._final_slip_matches(identity, stake_cents, fresh_odds, payout_cents)
        if not final_ok:
            return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "betslip_changed_before_ready",
                         health=post_pick_health, audit_seq=fill_seq)
        stage_timings["fill_stake_ms"] = round(max(0.0, (time.monotonic() - stake_t0) * 1000.0), 2)
        ready_wall_ts = time.time()
        timings_out = _snapshot_timings(ready_at=ready_wall_ts)
        token = f"prep-{self._bookmaker}-{secrets.token_hex(8)}"
        res = PrepareLegResult(
            ready=True,
            status=AdapterPrepareStatus.READY,
            bookmaker=self._bookmaker,
            match_url=safe_url,
            market=market,
            selection=selection,
            stake_eur=valid_stake,
            min_acceptable_odds=min_odds,
            prepared_at=self._now(now_ts),
            observed_odds=fresh_odds,
            potential_payout_cents=payout_cents,
            max_stake_cents=post_cap.offered_max_stake_cents if post_cap.detected else None,
            selection_id=selection_id,
            market_id=market_id,
            submit_selector=sub_sel,
            submit_xy=sub_xy,
            betslip_verified=True,
            prepare_token=token,
            session_health=post_pick_health,
            stake_cap_banner=post_cap if post_cap.detected else None,
            anomaly_code=AnomalyCode.NONE,
            reason="ok",
            audit_step_seq=fill_seq,
            _leg_identity=identity,
            _leg_mark=leg_mark,
            _dry_run_only=dry_run_only,
            metadata={
                "selector_status": self._selectors.selector_status,
                "stake_selector": stake_sel,
                "timings": timings_out,
            },
        )
        self._last_owned_prepared = res
        return res

    def _confirmed_empty(self) -> tuple[bool, str]:
        return self._is_betslip_clean_empty()

    def _wait_for_empty(self) -> tuple[bool, str]:
        ok, reason = False, "clear_driver_error"
        for step in range(26):
            if step:
                self._driver.wait_ms(30)
            try:
                ok, reason = self._confirmed_empty()
            except BrowserDriverError:
                continue  # The removed row can vanish mid-read. Read again, never click again.
            if ok:
                break
        return ok, reason

    def _allow_mark_clear(self, dry_run: Optional[bool]) -> bool:
        guard = getattr(self, "_pilot_guard", None)
        return (
            (dry_run is None or dry_run is True)
            and os.environ.get(PHASE_B_LIVE_EXECUTION_ENV, "0").strip() == "0"
            and not getattr(guard, "is_armed", False)
            and not getattr(guard, "allow_live_submit", False)
        )

    def clear_prepared_leg(
        self, prepared: Any, *, audit: Any = None, leg: Optional[str] = None, dry_run: Optional[bool] = None,
    ) -> bool:
        """One scoped removal only. Never clear a pre-existing, changed or additional pick."""
        mark = getattr(prepared, "_leg_mark", None)
        known = bool(
            prepared
            and (
                prepared.ready
                or mark is not None
                or (
                    getattr(prepared, "_leg_identity", None) is not None
                    and prepared.status not in (
                        AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                        AdapterPrepareStatus.SESSION_UNHEALTHY,
                        AdapterPrepareStatus.NAVIGATION_ERROR,
                    )
                )
            )
        )
        identity = self._prepared_identity(prepared) if known else None
        if not self._allow_mark_clear(dry_run) or (known and prepared.ready and identity is None):
            mark = None  # LIVE requires identity on every ownership re-read, never a mark fallback.
        return self._clear_one_leg(known, identity, mark, audit=audit, leg=leg)

    def clear_owned_leg(
        self,
        mark: _LegMark,
        *,
        audit: Any = None,
        leg: Optional[str] = None,
        dry_run: bool = True,
    ) -> bool:
        """Remove the leg an interrupted DRY-RUN left behind. The caller holds the durable record of our click.

        Strictly rejected in LIVE mode (``not dry_run`` or armed ``pilot_guard``):
        matches Lean ``live_clear_rejects_durable_dry_mark``.
        """
        if dry_run is not True or not self._allow_mark_clear(dry_run):
            return self._clear_one_leg(False, None, None, audit=audit, leg=leg)
        return self._clear_one_leg(True, None, mark, audit=audit, leg=leg)

    def _owns_leg(self, row, identity, mark) -> bool:
        # Suspension or a new price must not strand our own pick on the slip.
        info = self._read_betslip_leg_info(row)
        if self._same_leg(row, info, identity):
            return True
        return mark is not None and mark.matches(info, _leg_key(row, info))

    @_hit_proof_scope
    def _clear_one_leg(
        self,
        known,
        identity,
        mark,
        *,
        audit,
        leg: Optional[str] = None,
    ) -> bool:
        eff_audit = self._resolve_audit(audit)
        if isinstance(eff_audit, AuditRecorder) and "clear_betslip" not in VALID_AUDIT_ACTIONS:
            return False
        selector = ','.join(self._selectors.betslip_remove_marker)
        matched_sel = selector
        xy = None

        def finish(ok, reason=None, meta=None):
            self._last_owned_prepared = None
            out_meta = dict(meta) if isinstance(meta, Mapping) else {}
            if not ok:
                out_meta["quarantine_slot"] = True
            self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="CLEANUP",
                action="clear_betslip",
                selector=matched_sel,
                click_xy=xy,
                outcome="ok" if ok else "clear_incomplete",
                error=None if ok else reason,
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
                meta=out_meta or None,
            )
            return ok

        try:
            empty, reason = self._confirmed_empty()
            if empty:
                return finish(True, meta={"already_empty": True})
            if not known or not self.check_session_health(record_audit=False).healthy:
                return finish(False, "unverified_preparation_or_session")
            rows = self._betslip_leg_elements()
            if not (identity or mark) or len(rows) != 1:
                return finish(False, reason if not rows else "unverified_ownership")
            row = rows[0]
            if not self._owns_leg(row, identity, mark):
                return finish(False, "unverified_ownership")
            controls = [el for el in row.query_all(selector) if el.is_visible()]
            if len(controls) != 1 or _is_unsafe_control(controls[0]):
                return finish(False, "clear_unavailable_or_ambiguous")
            for cand_sel in self._selectors.betslip_remove_marker:
                if any(el.is_visible() for el in row.query_all(cand_sel)):
                    matched_sel = cand_sel
                    break
            target = controls[0]
            xy, error = self._prepare_click_target(target)
            if error or not xy:
                return finish(False, error or "hit_target_unverifiable", self._occlusion_meta(selector=matched_sel))
            if (_is_unsafe_control(target) or len(self._betslip_leg_elements()) != 1
                    or not self._owns_leg(row, identity, mark)):
                return finish(False, "unverified_ownership")
            target.click(timeout_ms=800)
            ok, reason = self._wait_for_empty()
        except _GUARD_ERRORS as exc:
            if isinstance(exc, BrowserDriverError) and hasattr(self, "_input_failure"):
                _, fail_meta, fail_reason = self._input_failure(exc, selector=matched_sel)
                return finish(False, fail_reason, fail_meta)
            return finish(False, "clear_driver_error", self._occlusion_meta(selector=matched_sel, exc=exc))
        return finish(ok, reason)

    @_hit_proof_scope
    def clear_betslip(
        self,
        *,
        prepared: Any = None,
        mark: Optional[_LegMark] = None,
        audit: Any = None,
        leg: Optional[str] = None,
        dry_run: Optional[bool] = None,
    ) -> bool:
        """Ownership-verified single-leg betslip clear without EVER clicking Submit or unowned picks."""
        if prepared is None:
            if mark is not None:
                return self.clear_owned_leg(mark, audit=audit, leg=leg, dry_run=dry_run is None or dry_run is True)
            prepared = getattr(self, "_last_owned_prepared", None)
        return self.clear_prepared_leg(prepared, audit=audit, leg=leg, dry_run=dry_run)

    @_hit_proof_scope
    def recheck_prepared_leg(
        self,
        prepared: PrepareLegResult,
        *,
        new_stake_eur: Optional[int] = None,
        min_acceptable_odds: Optional[Decimal | str | int] = None,
        audit: Any = None,
        leg: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> PrepareLegResult:
        """Fast in-place recheck (and optional stake update) on an already-open prepared tab."""
        self._last_owned_prepared = None
        now = self._now(now_ts)
        eff_audit = self._resolve_audit(audit)
        min_odds = (
            coerce_exact_odds(min_acceptable_odds, "min_acceptable_odds")
            if min_acceptable_odds is not None
            else prepared.min_acceptable_odds
        )
        target_stake = prepared.stake_eur if new_stake_eur is None else new_stake_eur
        valid_stake, stake_err = _validate_whole_euro_stake(target_stake)
        if valid_stake is None:
            return PrepareLegResult(
                ready=False,
                status=AdapterPrepareStatus.INVALID_STAKE,
                bookmaker=self._bookmaker,
                match_url=prepared.match_url,
                market=prepared.market,
                selection=prepared.selection,
                stake_eur=0,
                min_acceptable_odds=min_odds,
                prepared_at=now,
                selection_id=prepared.selection_id,
                market_id=prepared.market_id,
                anomaly_code=AnomalyCode.NONE,
                reason=stake_err or "invalid_stake",
            )
        stake_cents = valid_stake * 100

        def _fail(
            status: AdapterPrepareStatus,
            reason: str,
            *,
            anomaly: AnomalyCode = AnomalyCode.NONE,
            observed_odds: Optional[Decimal] = None,
            max_stake_cents: Optional[int] = None,
            payout_cents: Optional[int] = None,
            health: Optional[SessionHealthResult] = None,
            cap_banner: Optional[StakeCapBanner] = None,
            audit_seq: Optional[int] = None,
            reported_stake_eur: Optional[int] = None,
        ) -> PrepareLegResult:
            eff_rep_stake = prepared.stake_eur if reported_stake_eur is None else int(reported_stake_eur)
            return PrepareLegResult(
                ready=False,
                status=status,
                bookmaker=self._bookmaker,
                match_url=prepared.match_url,
                market=prepared.market,
                selection=prepared.selection,
                stake_eur=eff_rep_stake,
                min_acceptable_odds=min_odds,
                prepared_at=self._now(now_ts),
                observed_odds=observed_odds,
                potential_payout_cents=payout_cents,
                max_stake_cents=max_stake_cents,
                selection_id=prepared.selection_id,
                market_id=prepared.market_id,
                betslip_verified=False,
                session_health=health,
                stake_cap_banner=cap_banner,
                anomaly_code=anomaly,
                reason=reason,
                audit_step_seq=audit_seq,
                metadata={"rechecked_in_place": True, "prepared_stake_cents": eff_rep_stake * 100},
            )

        health = self.check_session_health(
            observed_at=now,
            record_audit=False,
            state="RECHECK",
            audit=eff_audit,
            leg=leg,
        )
        if not health.healthy:
            return _fail(
                AdapterPrepareStatus.SESSION_UNHEALTHY,
                f"recheck_session_unhealthy:{health.status.value}:{health.detail}",
                anomaly=health.anomaly_code,
                health=health,
            )

        legs = self._betslip_leg_elements()
        if len(legs) != 1:
            return _fail(
                AdapterPrepareStatus.SELECTION_NOT_FOUND if len(legs) == 0 else AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                f"recheck_betslip_leg_count:{len(legs)}",
                health=health,
            )
        leg_info = self._read_betslip_leg_info(legs[0])
        observed_odds: Optional[Decimal] = leg_info["live_odds"]
        if leg_info["suspended"]:
            return _fail(
                AdapterPrepareStatus.SELECTION_SUSPENDED,
                self._closed_leg_reason(leg_info, "recheck_selection_suspended"),
                observed_odds=observed_odds,
                health=health,
            )
        identity = self._prepared_identity(prepared)
        if not self._same_leg(legs[0], leg_info, identity):
            return _fail(
                AdapterPrepareStatus.SELECTION_AMBIGUOUS,
                "recheck_betslip_selection_mismatch",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=health,
            )
        if observed_odds is None:
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                "recheck_live_odds_missing",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                health=health,
            )
        if observed_odds < min_odds:
            return _fail(
                AdapterPrepareStatus.ODDS_DROPPED,
                f"recheck_odds_dropped:{observed_odds}<{min_odds}",
                observed_odds=observed_odds,
                health=health,
            )

        # Always read the live DOM stake input and fill + readback-verify whenever
        # DOM stake != target stake_cents (NEVER trust prepared.stake_eur alone!).
        stake_sel, stake_el, stake_loc_err = self._locate_stake_input()
        if stake_el is None or stake_loc_err is not None:
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                stake_loc_err or "recheck_stake_input_unavailable",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=health,
            )
        if not self._stake_field_matches(stake_el, stake_sel):
            return _fail(AdapterPrepareStatus.SUBMIT_UNAVAILABLE, "recheck_stake_input_identity_mismatch", health=health)
        current_dom_raw = stake_el.input_value()
        current_dom_cents = parse_eur_cents(current_dom_raw)
        fill_seq: Optional[int] = prepared.audit_step_seq
        dom_stake_eur = (
            current_dom_cents // 100
            if (current_dom_cents is not None and current_dom_cents >= 100 and current_dom_cents % 100 == 0)
            else prepared.stake_eur
        )
        if current_dom_cents != stake_cents:
            stake_xy, stake_xy_err = self._prepare_click_target(stake_el)
            if stake_xy_err is not None or stake_xy is None:
                seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="RECHECK",
                    action="fill_stake",
                    selector=stake_sel,
                    expected_odds=min_odds,
                    observed_odds=observed_odds,
                    stake_eur=valid_stake,
                    outcome="hit_target_blocked" if (stake_xy_err or "").startswith("hit_target_blocked") else "stake_input_unclickable",
                    error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                    error=stake_xy_err,
                    after_screenshot=self._safe_screenshot(),
                    meta=self._occlusion_meta(selector=stake_sel),
                )
                return _fail(
                    AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                    f"recheck_stake_input_unclickable:{stake_xy_err}",
                    anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                    observed_odds=observed_odds,
                    health=health,
                    audit_seq=seq,
                    reported_stake_eur=dom_stake_eur,
                )
            before_png = self._safe_screenshot()
            if not self._still_valid(identity, min_odds) or not self._stake_field_matches(stake_el, stake_sel):
                return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "recheck_identity_changed_before_stake",
                             health=health, reported_stake_eur=dom_stake_eur)
            try:
                stake_el.fill(str(valid_stake))
            except BrowserDriverError as exc:
                outcome, meta, reason = self._input_failure(exc, selector=stake_sel)
                seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="RECHECK",
                    action="fill_stake",
                    selector=stake_sel,
                    click_xy=stake_xy,
                    expected_odds=min_odds,
                    observed_odds=observed_odds,
                    stake_eur=valid_stake,
                    outcome=outcome,
                    error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                    error=sanitize_text(str(exc)),
                    before_screenshot=before_png,
                    after_screenshot=self._safe_screenshot(),
                    meta=meta,
                )
                return _fail(
                    AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                    f"recheck_stake_fill_failed:{reason}",
                    anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                    observed_odds=observed_odds,
                    health=health,
                    audit_seq=seq,
                    reported_stake_eur=dom_stake_eur,
                )
            self._driver.wait_ms(150)
            readback_raw = stake_el.input_value() if self._stake_field_matches(stake_el, stake_sel) else ""
            readback_cents = parse_eur_cents(readback_raw)
            after_png = self._safe_screenshot()
            fill_ok = readback_cents == stake_cents
            fill_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="RECHECK",
                action="fill_stake",
                selector=stake_sel,
                element_text=readback_raw,
                click_xy=stake_xy,
                expected_odds=min_odds,
                observed_odds=observed_odds,
                stake_eur=valid_stake,
                outcome="ok" if fill_ok else "stake_readback_mismatch",
                error=None if fill_ok else f"stake_readback={readback_raw!r} != {stake_cents}",
                before_screenshot=before_png,
                after_screenshot=after_png,
                mark_click=True,
            )
            if not fill_ok:
                return _fail(
                    AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                    f"recheck_stake_readback_mismatch:{readback_cents}!={stake_cents}",
                    anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                    observed_odds=observed_odds,
                    health=health,
                    audit_seq=fill_seq,
                    reported_stake_eur=dom_stake_eur,
                )
            dom_stake_eur = valid_stake
            fresh_legs = self._betslip_leg_elements()
            if len(fresh_legs) != 1:
                return _fail(
                    AdapterPrepareStatus.BETSLIP_NOT_EMPTY,
                    f"recheck_betslip_leg_count_changed:{len(fresh_legs)}",
                    health=health,
                    audit_seq=fill_seq,
                    reported_stake_eur=dom_stake_eur,
                )
            fresh_info = self._read_betslip_leg_info(fresh_legs[0])
            observed_odds = fresh_info["live_odds"]
            if not fresh_info["suspended"] and not self._same_leg(fresh_legs[0], fresh_info, identity):
                return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "recheck_betslip_changed_after_stake",
                             health=health, audit_seq=fill_seq, reported_stake_eur=dom_stake_eur)
            if fresh_info["suspended"] or observed_odds is None or observed_odds < min_odds:
                return _fail(
                    AdapterPrepareStatus.SELECTION_SUSPENDED if fresh_info["suspended"] else AdapterPrepareStatus.ODDS_DROPPED,
                    f"recheck_post_fill_invalid:odds={observed_odds}",
                    observed_odds=observed_odds,
                    health=health,
                    audit_seq=fill_seq,
                    reported_stake_eur=dom_stake_eur,
                )
        else:
            dom_stake_eur = valid_stake

        post_cap = self._scan_stake_cap_banner()
        if post_cap.detected and (
            post_cap.offered_max_stake_cents is None or post_cap.offered_max_stake_cents < stake_cents
        ):
            return _fail(
                AdapterPrepareStatus.STAKE_CAPPED,
                f"recheck_stake_capped:{post_cap.offered_max_stake_cents}<{stake_cents}",
                observed_odds=observed_odds,
                max_stake_cents=post_cap.offered_max_stake_cents,
                health=health,
                cap_banner=post_cap,
                audit_seq=fill_seq,
                reported_stake_eur=dom_stake_eur,
            )

        payout_cents = self._read_betslip_payout_cents()
        if payout_cents is None:
            return _fail(
                AdapterPrepareStatus.PAYOUT_MISMATCH,
                "recheck_potential_payout_missing",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                health=health,
                audit_seq=fill_seq,
                reported_stake_eur=dom_stake_eur,
            )
        floor_pay, round_pay = _expected_payout_bounds_cents(stake_cents, observed_odds)
        if payout_cents <= stake_cents or min(abs(payout_cents - floor_pay), abs(payout_cents - round_pay)) > 2:
            return _fail(
                AdapterPrepareStatus.PAYOUT_MISMATCH,
                f"recheck_potential_payout_mismatch:observed={payout_cents},expected~={round_pay}",
                observed_odds=observed_odds,
                payout_cents=payout_cents,
                health=health,
                audit_seq=fill_seq,
                reported_stake_eur=dom_stake_eur,
            )

        sub_sel, sub_btn, sub_err = self._locate_submit_button()
        if sub_btn is None or sub_err is not None:
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                sub_err or "recheck_submit_button_unavailable",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                payout_cents=payout_cents,
                health=health,
                audit_seq=fill_seq,
                reported_stake_eur=dom_stake_eur,
            )
        if not self._submit_amount_shown(sub_btn, stake_cents, dry_run_only=prepared._dry_run_only):
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                "recheck_submit_amount_mismatch",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                payout_cents=payout_cents,
                health=health,
                audit_seq=fill_seq,
                reported_stake_eur=dom_stake_eur,
            )
        sub_xy, sub_xy_err = self._prepare_click_target(sub_btn)
        if sub_xy_err is not None or sub_xy is None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="RECHECK",
                action="pre_submit_check",
                selector=sub_sel,
                expected_odds=min_odds,
                observed_odds=observed_odds,
                stake_eur=valid_stake,
                outcome="hit_target_blocked" if (sub_xy_err or "").startswith("hit_target_blocked") else "submit_unavailable",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=sub_xy_err,
                after_screenshot=self._safe_screenshot(),
                meta=self._occlusion_meta(selector=sub_sel),
            )
            return _fail(
                AdapterPrepareStatus.SUBMIT_UNAVAILABLE,
                f"recheck_submit_button_unclickable:{sub_xy_err}",
                anomaly=AnomalyCode.DOM_SELECTOR_MISSING,
                observed_odds=observed_odds,
                payout_cents=payout_cents,
                health=health,
                audit_seq=seq,
                reported_stake_eur=dom_stake_eur,
            )

        if not self._final_slip_matches(identity, stake_cents, observed_odds, payout_cents):
            return _fail(AdapterPrepareStatus.SELECTION_AMBIGUOUS, "recheck_betslip_changed_before_ready",
                         health=health, audit_seq=fill_seq, reported_stake_eur=dom_stake_eur)
        token = f"prep-{self._bookmaker}-{secrets.token_hex(8)}"
        res = PrepareLegResult(
            ready=True,
            status=AdapterPrepareStatus.READY,
            bookmaker=self._bookmaker,
            match_url=prepared.match_url,
            market=prepared.market,
            selection=prepared.selection,
            stake_eur=valid_stake,
            min_acceptable_odds=min_odds,
            prepared_at=self._now(now_ts),
            observed_odds=observed_odds,
            potential_payout_cents=payout_cents,
            max_stake_cents=post_cap.offered_max_stake_cents if post_cap.detected else None,
            selection_id=prepared.selection_id,
            market_id=prepared.market_id,
            submit_selector=sub_sel,
            submit_xy=sub_xy,
            betslip_verified=True,
            prepare_token=token,
            session_health=health,
            stake_cap_banner=post_cap if post_cap.detected else None,
            anomaly_code=AnomalyCode.NONE,
            reason="ok",
            audit_step_seq=fill_seq,
            _leg_identity=identity,
            _dry_run_only=prepared._dry_run_only,
            metadata={
                "selector_status": self._selectors.selector_status,
                "rechecked_in_place": True,
                "stake_selector": stake_sel,
            },
        )
        self._last_owned_prepared = res if (res._leg_identity is not None or res._leg_mark is not None) else None
        return res

    # ------------------------------------------------------------------
    # Receipt & rejection parsers (overridable by bookmaker subclasses)
    # ------------------------------------------------------------------

    @staticmethod
    def _ambiguous_receipt() -> dict[str, Any]:
        # Stop polling before a rejection banner or one of the tickets can win.
        return {"status": TicketReadStatus.UNKNOWN, "ticket_id": None, "selector": None,
                "accepted_stake_cents": None, "accepted_odds": None, "raw_status": "multiple_receipts",
                "outer_html": "", "text": ""}

    def _inspect_receipt_modal(self) -> Optional[dict[str, Any]]:
        selectors = self._selectors.ticket_receipt
        if selectors and type(self._driver) in (ActiveCdpPageDriver, PlaywrightPageDriver):
            # A single DOM node can match several selectors. A CSS union
            # deduplicates those nodes before checking receipt cardinality.
            selectors = (", ".join(selectors),)
        for sel in selectors:
            els = self._driver.query_all(sel)
            vis = [el for el in els if el.is_visible()]
            if not vis:
                continue
            if len(vis) != 1 or any(other.is_visible() and other is not vis[0]
                                    for alt in selectors if alt != sel
                                    for other in self._driver.query_all(alt)):
                return self._ambiguous_receipt()
            el = vis[0]
            tid = _clean_ticket_id(
                el.get_attribute("data-ticket-id")
                or el.get_attribute("data-id")
                or _first_element_text(el, TICKET_ID_SUBSELECTORS)
            )
            raw_status = (
                el.get_attribute("data-ticket-status")
                or el.get_attribute("data-status")
                or _first_element_text(el, TICKET_STATUS_SUBSELECTORS)
                or ""
            )
            parsed_status = parse_ticket_status(raw_status)
            if parsed_status == TicketReadStatus.UNKNOWN:
                parsed_status = parse_ticket_status(el.inner_text())
            if parsed_status in (TicketReadStatus.ACCEPTED, TicketReadStatus.OPEN):
                # Another status source on the same row can contradict the first.
                signals = [el.get_attribute("data-status"), el.inner_text()]
                for selector in ("[data-ticket-status]", "[data-status]", *TICKET_STATUS_SUBSELECTORS):
                    for child in el.query_all(selector):
                        signals.extend((child.get_attribute("data-ticket-status"),
                                        child.get_attribute("data-status"), child.inner_text()))
                if any(parse_ticket_status(signal) == TicketReadStatus.REJECTED for signal in signals):
                    parsed_status = TicketReadStatus.UNKNOWN

            raw_odds = el.get_attribute("data-odds") or _first_element_text(el, TICKET_ODDS_SUBSELECTORS)
            odds = parse_odds_decimal(raw_odds) if raw_odds else _extract_odds_from_text(el.inner_text())

            stake_cents = _parse_int_attr(el.get_attribute("data-stake-cents"))
            if stake_cents is None:
                raw_stake = el.get_attribute("data-stake") or _first_element_text(el, TICKET_STAKE_SUBSELECTORS)
                stake_cents = parse_eur_cents(raw_stake)

            # A refusal has no ticket. Keep the receipt's own native fields even
            # if they differ from the slip. A banner or display text cannot bind it.
            identity = {}
            native = _native_ids(el, receipt=True)
            intent, child_intent = native[5] if native else (None, None)
            if (native and (not child_intent or intent) and (intent is None or len(intent) <= 256)
                    and (parsed_status == TicketReadStatus.REJECTED or (tid and native[4][0] == tid))):
                for key, (own, _) in zip(("fixture", "market_id", "selection_id", "outcome"), native):
                    if own and len(own) <= 256 and not own.startswith(("{", "[")):
                        identity[key] = own
                if parsed_status != TicketReadStatus.REJECTED:
                    identity["intent_id"] = intent
            if parsed_status == TicketReadStatus.REJECTED:
                # Require a single explicit negative acknowledgement without fill fields.
                if (not native or any(native[4]) or tid or odds is not None or stake_cents is not None
                        or not intent or not intent.strip() or len(intent) > 256 or len(identity) != 4
                        or el.get_attribute("data-ticket-status") != "rejected"
                        or el.get_attribute("data-status") not in (None, "rejected")
                        or _norm_ci(el.inner_text()) not in ("", "rejected")
                        or any(el.get_attribute(k) is not None for k in (
                            "data-id", "data-stake-cents", "data-stake", "data-odds", "data-accepted-at",
                            "data-storno-activated", "data-storno-deadline"))
                        or any(el.query_all(sel) for sel in (
                            "[data-intent-id]", "[data-ticket-status]", "[data-status]", "[data-stake-cents]",
                            "[data-stake]", "[data-odds]", "[data-accepted-at]",
                            *TICKET_ID_SUBSELECTORS, *TICKET_ODDS_SUBSELECTORS,
                            *TICKET_STAKE_SUBSELECTORS, *TICKET_STATUS_SUBSELECTORS))):
                    parsed_status = TicketReadStatus.UNKNOWN
                else:
                    identity["intent_id"] = intent
            return {
                **identity,
                "selector": sel,
                "ticket_id": tid,
                "status": parsed_status,
                "raw_status": raw_status,
                "accepted_odds": odds,
                "accepted_stake_cents": stake_cents,
                "outer_html": el.outer_html(),
                "text": _norm_text(el.inner_text()),
            }
        return None

    def _snapshot_visible_alert_texts(self) -> frozenset[str]:
        """Snapshot normalized visible text of generic alert/error containers BEFORE a live click."""
        texts: set[str] = set()
        for sel in _GENERIC_ALERT_SELECTORS:
            try:
                els = self._driver.query_all(sel)
            except Exception:
                continue
            for el in els:
                try:
                    if not el.is_visible():
                        continue
                    txt = _norm_ci(el.inner_text())
                    if txt:
                        texts.add(txt)
                except Exception:
                    continue
        return frozenset(texts)

    def _inspect_error_banner(
        self,
        banner_selectors: Sequence[str],
        patterns: Sequence[str],
        *,
        pre_click_alerts: Optional[frozenset[str]] = None,
        strict_refund: bool = False,
        check_budget: Callable[[], None] | None = None,
    ) -> Optional[tuple[str, str]]:
        """Detect explicit rejection/error banners ONLY (NEVER scan unconstrained betslip text!)."""
        def visible_texts(selector):
            if strict_refund:
                text = refund_banner_text(self._driver, selector, check_budget)
                if text is not None:
                    yield _norm_text(text)
                return
            for el in self._driver.query_all(selector):
                if el.is_visible():
                    yield _norm_text(el.inner_text())

        for sel in banner_selectors:
            for txt in visible_texts(sel):
                if not txt:
                    continue
                low = txt.casefold()
                if not strict_refund and any(phrase in low for phrase in _BENIGN_ODDS_ACCEPT_PHRASES):
                    continue
                return sel, sanitize_text(txt)

        # Secondary check strictly restricted to explicit alert/toast/error containers
        # (and newly appearing after click when pre_click_alerts was snapshotted).
        for sel in _GENERIC_ALERT_SELECTORS:
            if sel in banner_selectors:
                continue
            for txt in visible_texts(sel):
                if not txt:
                    continue
                low = txt.casefold()
                if strict_refund:
                    # A generic alert can conflict with a refund without being
                    # a known rejection. Never infer a refusal from such text.
                    if pre_click_alerts is not None and low in pre_click_alerts:
                        raise StornoConfirmationError("refund_conflict")
                    if any(pat.lower() in low for pat in patterns):
                        return sel, sanitize_text(txt)
                    raise StornoConfirmationError("refund_conflict")
                if pre_click_alerts is not None and low in pre_click_alerts:
                    continue
                if any(phrase in low for phrase in _BENIGN_ODDS_ACCEPT_PHRASES):
                    continue
                for pat in patterns:
                    if pat.lower() in low:
                        return sel, sanitize_text(txt)
        return None

    # ------------------------------------------------------------------
    # 3. submit_leg()
    # ------------------------------------------------------------------

    @_hit_proof_scope
    def submit_leg(
        self,
        prepared_leg: PrepareLegResult,
        *,
        dry_run: bool = True,
        pilot_guard: Optional[PilotArmGuard] = None,
        receipt_timeout_s: float = 15.0,
        audit: Any = None,
        leg: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> SubmitLegResult:
        """Submit a prepared leg (defaults to ``dry_run=True``; ZERO retry on ``UNCERTAIN``)."""
        if type(dry_run) is not bool:
            raise TypeError("submit_leg(dry_run=...) must be a strict bool")

        now = self._now(now_ts)
        eff_audit = self._resolve_audit(audit)

        if not isinstance(prepared_leg, PrepareLegResult):
            raise TypeError(f"prepared_leg must be a PrepareLegResult, got {type(prepared_leg).__name__}")
        if prepared_leg.bookmaker != self._bookmaker:
            raise ValueError(
                f"prepared_leg.bookmaker={prepared_leg.bookmaker!r} != adapter bookmaker={self._bookmaker!r}"
            )
        if not prepared_leg.ready or prepared_leg.status != AdapterPrepareStatus.READY:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="SUBMIT",
                action="error",
                stake_eur=prepared_leg.stake_eur if prepared_leg.stake_eur > 0 else None,
                outcome="prepared_leg_not_ready",
                error=f"prepared_leg not ready: {prepared_leg.status.value}:{prepared_leg.reason}",
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=now,
                anomaly_code=prepared_leg.anomaly_code,
                reason=f"prepared_leg_not_ready:{prepared_leg.status.value}",
                audit_step_seq=seq,
            )

        # Strict master pilot lock gate BEFORE touching DOM when dry_run=False.
        if not dry_run:
            guard = pilot_guard if pilot_guard is not None else self._pilot_guard
            try:
                guard.assert_armed(
                    bookmaker=self._bookmaker,
                    operation="submit_leg",
                    stake_eur=prepared_leg.stake_eur,
                    now_ts=now,
                )
            except KillSwitchEngagedError as exc:
                self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT",
                    action="error",
                    expected_odds=prepared_leg.min_acceptable_odds,
                    stake_eur=prepared_leg.stake_eur,
                    outcome="kill_switch_engaged",
                    error_code=AnomalyCode.OPERATOR_EMERGENCY_STOP.value,
                    error=str(exc),
                )
                raise
            except PilotLockError as exc:
                self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT",
                    action="error",
                    expected_odds=prepared_leg.min_acceptable_odds,
                    stake_eur=prepared_leg.stake_eur,
                    outcome="pilot_lock_refused",
                    error_code=AnomalyCode.OPERATOR_EMERGENCY_STOP.value,
                    error=str(exc),
                )
                raise

            if prepared_leg._dry_run_only:
                return SubmitLegResult(
                    status=AdapterSubmitStatus.ABORTED, bookmaker=self._bookmaker, dry_run=False,
                    observed_at=now, reason="dry_run_only_preparation",
                )
            if self.receipt_binding_verified is not True:
                return SubmitLegResult(
                    status=AdapterSubmitStatus.ABORTED, bookmaker=self._bookmaker, dry_run=False,
                    observed_at=now, anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                    reason="receipt_binding_unverified",
                )

        # Immediate pre-submit session health & live betslip verification.
        health = self.check_session_health(
            observed_at=self._now(now_ts),
            record_audit=True,
            state="PRE_SUBMIT",
            audit=eff_audit,
            leg=leg,
        )
        if not health.healthy:
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                anomaly_code=health.anomaly_code,
                reason=f"pre_submit_session_unhealthy:{health.status.value}:{health.detail}",
                session_health=health,
                audit_step_seq=health.audit_step_seq,
            )

        legs = self._betslip_leg_elements()
        if len(legs) != 1:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                expected_odds=prepared_leg.min_acceptable_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="betslip_leg_count_invalid",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=f"expected 1 betslip leg, found {len(legs)}",
                before_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                reason=f"pre_submit_betslip_leg_count:{len(legs)}",
                session_health=health,
                audit_step_seq=seq,
            )

        leg_info = self._read_betslip_leg_info(legs[0])
        live_odds: Optional[Decimal] = leg_info["live_odds"]
        if leg_info["suspended"]:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="selection_suspended",
                error="selection suspended before submit",
                before_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                reason="pre_submit_selection_suspended",
                session_health=health,
                audit_step_seq=seq,
            )

        identity = self._prepared_identity(prepared_leg)
        if not self._same_leg(legs[0], leg_info, identity):
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="selection_mismatch",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error="betslip selection does not match prepared_leg",
                before_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                reason="pre_submit_selection_mismatch",
                session_health=health,
                audit_step_seq=seq,
            )

        if live_odds is None or live_odds < prepared_leg.min_acceptable_odds:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="odds_dropped",
                error=f"live_odds={live_odds} < min_acceptable_odds={prepared_leg.min_acceptable_odds}",
                before_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                reason=f"pre_submit_odds_dropped:{live_odds}<{prepared_leg.min_acceptable_odds}",
                session_health=health,
                audit_step_seq=seq,
            )

        cap_banner = self._scan_stake_cap_banner()
        if cap_banner.detected and (
            cap_banner.offered_max_stake_cents is None
            or cap_banner.offered_max_stake_cents < prepared_leg.stake_cents
        ):
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                selector=cap_banner.selector_used,
                element_text=cap_banner.raw_text,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="stake_capped",
                error=f"stake_cap={cap_banner.offered_max_stake_cents} < {prepared_leg.stake_cents}",
                before_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                reason=f"pre_submit_stake_capped:{cap_banner.offered_max_stake_cents}",
                session_health=health,
                audit_step_seq=seq,
            )

        _stake_sel, stake_el, stake_err = self._locate_stake_input()
        stake_value = (stake_el.input_value() if stake_el is not None and stake_err is None
                       and self._stake_field_matches(stake_el, _stake_sel) else None)
        if stake_value is None or parse_eur_cents(stake_value) != prepared_leg.stake_cents:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="stake_value_changed",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=stake_err or f"stake_value_drifted:{stake_value!r}",
                before_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                reason="pre_submit_stake_value_drifted",
                session_health=health,
                audit_step_seq=seq,
            )

        sub_sel, sub_btn, sub_err = self._locate_submit_button()
        if sub_btn is None or sub_err is not None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                selector=sub_sel,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="submit_unavailable",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=sub_err or "submit_button_unavailable",
                before_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                submit_selector=sub_sel,
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                reason=f"pre_submit_{sub_err or 'submit_unavailable'}",
                session_health=health,
                audit_step_seq=seq,
            )

        submit_xy, xy_err = self._prepare_click_target(sub_btn)
        if xy_err is not None or submit_xy is None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="pre_submit_check",
                selector=sub_sel,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="hit_target_blocked" if (xy_err or "").startswith("hit_target_blocked") else "submit_bbox_invalid",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=xy_err,
                before_screenshot=self._safe_screenshot(),
                after_screenshot=self._safe_screenshot(),
                meta=self._occlusion_meta(selector=sub_sel),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                submit_selector=sub_sel,
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                reason=f"pre_submit_{xy_err}",
                session_health=health,
                audit_step_seq=seq,
            )

        submit_label = _norm_text(sub_btn.inner_text())
        pre_submit_png = self._safe_screenshot()
        betslip_dom = self._capture_dom_html(self._selectors.betslip_wrapper)

        self._record_audit(
            audit=eff_audit,
            leg=leg,
            state="PRE_SUBMIT",
            action="pre_submit_check",
            selector=sub_sel,
            element_text=submit_label,
            click_xy=submit_xy,
            expected_odds=prepared_leg.min_acceptable_odds,
            observed_odds=live_odds,
            stake_eur=prepared_leg.stake_eur,
            outcome="ready",
            before_screenshot=pre_submit_png,
            dom_snapshot=betslip_dom,
            mark_click=False,
        )

        trace = getattr(self, '_submit_trace', None)
        bound = True
        if trace:
            _, wrappers = self._query_visible(self._selectors.betslip_wrapper)
            bound = (live_odds == prepared_leg.observed_odds and len(wrappers) == 1
                     and isinstance(sub_btn, ActiveCdpElement)
                     and sub_btn.bind_wager(wrappers[0], legs[0], stake_el, prepared_leg.stake_cents, trace.deadline)
                     and (leg == 'LEG2' or (leg == 'LEG1' and self.supervised_storno_evidence(prepared_leg))))
        if not bound or not self._final_slip_matches(identity, prepared_leg.stake_cents, live_odds, None):
            seq = self._record_audit(
                audit=eff_audit, leg=leg, state="PRE_SUBMIT", action="pre_submit_check",
                outcome="betslip_changed", error="betslip_changed_before_final_check",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value, after_screenshot=self._safe_screenshot(),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED, bookmaker=self._bookmaker, dry_run=dry_run,
                observed_at=self._now(now_ts), anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                reason="pre_submit_betslip_changed", session_health=health, audit_step_seq=seq,
            )

        # The amount the bookmaker itself is about to take, read again after the last slip check.
        if self._submit_label_shows_stake:
            submit_label = _norm_text(sub_btn.inner_text())
        dry_run_only = (dry_run and prepared_leg._dry_run_only
                        and (pilot_guard is None or pilot_guard.allow_live_submit is False))
        if not self._submit_label_matches(submit_label, prepared_leg.stake_cents, dry_run_only=dry_run_only):
            seq = self._record_audit(
                audit=eff_audit, leg=leg, state="PRE_SUBMIT", action="pre_submit_check",
                selector=sub_sel, element_text=submit_label, stake_eur=prepared_leg.stake_eur,
                outcome="submit_amount_mismatch", error="submit_button_amount_is_not_the_stake",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value, after_screenshot=self._safe_screenshot(),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED, bookmaker=self._bookmaker, dry_run=dry_run,
                observed_at=self._now(now_ts), observed_odds=live_odds, submit_selector=sub_sel,
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING, reason="pre_submit_stake_amount_mismatch",
                session_health=health, audit_step_seq=seq,
            )

        odds_policy = self._odds_policy()
        if not dry_run and odds_policy is not None and odds_policy not in self._safe_odds_policies:
            seq = self._record_audit(
                audit=eff_audit, leg=leg, state="PRE_SUBMIT", action="pre_submit_check",
                stake_eur=prepared_leg.stake_eur, outcome="odds_policy_unproven", error="odds_policy_not_proved_safe",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value, meta={"odds_policy": odds_policy},
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED, bookmaker=self._bookmaker, dry_run=False,
                observed_at=self._now(now_ts), observed_odds=live_odds, submit_selector=sub_sel,
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING, reason="pre_submit_odds_policy_unproven",
                session_health=health, audit_step_seq=seq,
            )

        # Final pre-submit / DRY_RUN_HALT revalidation: overlay may have appeared
        # after the earlier _prepare_click_target (e.g. /kurzy promo). Non-clicking only.
        _halt_hit_err = self._assert_hit_target_safe(sub_btn)
        if _halt_hit_err is not None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="DRY_RUN_HALT" if dry_run else "PRE_SUBMIT",
                action="dry_run_halt" if dry_run else "pre_submit_check",
                selector=sub_sel,
                element_text=submit_label,
                click_xy=submit_xy,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="hit_target_blocked",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=_halt_hit_err,
                before_screenshot=pre_submit_png,
                after_screenshot=self._safe_screenshot(),
                meta=self._occlusion_meta(selector=sub_sel),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=dry_run,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                submit_selector=sub_sel,
                submit_xy=submit_xy,
                anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING,
                reason=f"hit_target_blocked:{_halt_hit_err}",
                session_health=health,
                audit_step_seq=seq,
            )

        # DRY RUN HALT: stop 1 mm before clicking Submit (ZERO real click!).
        if dry_run:
            halt_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="DRY_RUN_HALT",
                action="dry_run_halt",
                selector=sub_sel,
                element_text=submit_label,
                click_xy=submit_xy,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="dry_run_halt",
                before_screenshot=pre_submit_png,
                dom_snapshot=betslip_dom,
                mark_click=True,
                meta={"dry_run": True, "zero_submit_click": True, "odds_policy": odds_policy},
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.DRY_RUN_HALT,
                bookmaker=self._bookmaker,
                dry_run=True,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                storno_window_seconds=self.storno_window_seconds,
                submit_selector=sub_sel,
                submit_xy=submit_xy,
                anomaly_code=AnomalyCode.NONE,
                reason="dry_run_halt_before_submit_click",
                session_health=health,
                audit_step_seq=halt_seq,
                metadata={"submit_label": submit_label},
            )

        # LIVE SUBMIT: click Submit EXACTLY ONCE — STRICTLY ZERO BLIND RETRY!
        if trace:
            trace.begin(sub_btn, self._selectors)
        if self._inspect_receipt_modal() is not None:
            return SubmitLegResult(status=AdapterSubmitStatus.ABORTED, bookmaker=self._bookmaker,
                                   dry_run=False, observed_at=self._now(), reason='preexisting_receipt')
        pre_click_alerts = self._snapshot_visible_alert_texts()
        click_timeout_ms = max(1000, min(int(receipt_timeout_s * 1000), 10000))
        click_exc: Optional[Exception] = None
        try:
            sub_btn.click(timeout_ms=click_timeout_ms)
            self._last_owned_prepared = None
            if trace:
                trace.mark("click_delivered")
        except Exception as exc:
            click_exc = exc

        if isinstance(click_exc, ElementClickInterceptedError):
            # Certified pre-press obstruction: press never dispatched, safe to ABORT (not UNCERTAIN).
            after_err_png = self._safe_screenshot()
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="PRE_SUBMIT",
                action="submit_click",
                selector=sub_sel,
                element_text=submit_label,
                click_xy=submit_xy,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="hit_target_blocked",
                error_code=AnomalyCode.DOM_SELECTOR_MISSING.value,
                error=sanitize_text(str(click_exc)),
                before_screenshot=pre_submit_png,
                after_screenshot=after_err_png,
                mark_click=True,
                meta=self._occlusion_meta(selector=sub_sel, exc=click_exc),
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.ABORTED,
                bookmaker=self._bookmaker,
                dry_run=False,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                submit_selector=sub_sel,
                submit_xy=submit_xy,
                reason=f"hit_target_blocked:{sanitize_text(str(click_exc))}",
                session_health=health,
                audit_step_seq=seq,
            )

        if click_exc is not None:
            after_err_png = self._safe_screenshot()
            err_dom = self._capture_dom_html((*self._selectors.ticket_receipt, *self._selectors.betslip_wrapper))
            unc_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="SUBMIT_UNCERTAIN",
                action="submit_click",
                selector=sub_sel,
                element_text=submit_label,
                click_xy=submit_xy,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=live_odds,
                stake_eur=prepared_leg.stake_eur,
                outcome="uncertain",
                error_code=AnomalyCode.UNCERTAIN.value,
                error=f"submit_click_exception:{sanitize_text(str(click_exc))}",
                before_screenshot=pre_submit_png,
                after_screenshot=after_err_png,
                dom_snapshot=err_dom,
                mark_click=True,
                meta={"zero_retry": True},
            )
            return SubmitLegResult(
                status=AdapterSubmitStatus.UNCERTAIN,
                bookmaker=self._bookmaker,
                dry_run=False,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                storno_window_seconds=self.storno_window_seconds,
                submit_selector=sub_sel,
                submit_xy=submit_xy,
                anomaly_code=AnomalyCode.UNCERTAIN,
                reason=f"submit_click_exception_uncertain:{sanitize_text(str(click_exc))}",
                session_health=health,
                audit_step_seq=unc_seq,
            )

        # Passively poll & verify (READ-ONLY — NEVER re-click!).
        # Wrap FULL post-click polling & verification so NO exception escapes uncaught -> UNCERTAIN!
        try:
            deadline = time.monotonic() + max(0.2, float(receipt_timeout_s))
            receipt: Optional[dict[str, Any]] = None
            rejection: Optional[tuple[str, str]] = None
            post_gate_health: Optional[SessionHealthResult] = None

            while time.monotonic() < deadline:
                if trace:
                    trace.poll()
                receipt = self._inspect_receipt_modal()
                if receipt is not None:
                    break

                rejection = self._inspect_error_banner(
                    self._selectors.submit_error_banner,
                    self._selectors.submit_reject_patterns,
                    pre_click_alerts=pre_click_alerts,
                )
                if rejection is not None:
                    break

                cur_health = self.check_session_health(
                    observed_at=self._now(now_ts),
                    record_audit=False,
                    state="SUBMIT_POLL",
                    audit=eff_audit,
                    leg=leg,
                )
                if not cur_health.healthy and cur_health.anomaly_code != AnomalyCode.DOM_SELECTOR_MISSING:
                    post_gate_health = cur_health
                    break

                self._driver.wait_ms(int(self._poll_interval_s * 1000))

            after_png = self._safe_screenshot()

            if post_gate_health is not None:
                dom_after = self._capture_dom_html(self._selectors.betslip_wrapper)
                unc_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT_UNCERTAIN",
                    action="submit_click",
                    selector=sub_sel,
                    element_text=submit_label,
                    click_xy=submit_xy,
                    expected_odds=prepared_leg.min_acceptable_odds,
                    observed_odds=live_odds,
                    stake_eur=prepared_leg.stake_eur,
                    outcome="uncertain",
                    error_code=AnomalyCode.UNCERTAIN.value,
                    error=f"post_click_session_gate:{post_gate_health.status.value}:{post_gate_health.detail}",
                    before_screenshot=pre_submit_png,
                    after_screenshot=after_png,
                    dom_snapshot=dom_after,
                    mark_click=True,
                )
                return SubmitLegResult(
                    status=AdapterSubmitStatus.UNCERTAIN,
                    bookmaker=self._bookmaker,
                    dry_run=False,
                    observed_at=self._now(now_ts),
                    observed_odds=live_odds,
                    storno_window_seconds=self.storno_window_seconds,
                    submit_selector=sub_sel,
                    submit_xy=submit_xy,
                    anomaly_code=AnomalyCode.UNCERTAIN,
                    reason=f"post_click_session_gate:{post_gate_health.status.value}",
                    session_health=post_gate_health,
                    audit_step_seq=unc_seq,
                )

            if rejection is not None:
                rej_sel, rej_text = rejection
                err_dom = self._capture_dom_html((*self._selectors.submit_error_banner, *self._selectors.betslip_wrapper))
                self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT_REJECTED",
                    action="submit_click",
                    selector=sub_sel,
                    element_text=submit_label,
                    click_xy=submit_xy,
                    expected_odds=prepared_leg.min_acceptable_odds,
                    observed_odds=live_odds,
                    stake_eur=prepared_leg.stake_eur,
                    outcome="rejected",
                    error=rej_text,
                    before_screenshot=pre_submit_png,
                    after_screenshot=after_png,
                    dom_snapshot=err_dom,
                    mark_click=True,
                )
                rec_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT_REJECTED",
                    action="read_receipt",
                    selector=rej_sel,
                    element_text=rej_text,
                    expected_odds=prepared_leg.min_acceptable_odds,
                    observed_odds=live_odds,
                    stake_eur=prepared_leg.stake_eur,
                    outcome="rejected",
                    error=rej_text,
                    after_screenshot=after_png,
                    dom_snapshot=err_dom,
                )
                return SubmitLegResult(
                    status=AdapterSubmitStatus.REJECTED,
                    bookmaker=self._bookmaker,
                    dry_run=False,
                    observed_at=self._now(now_ts),
                    observed_odds=live_odds,
                    storno_window_seconds=self.storno_window_seconds,
                    submit_selector=sub_sel,
                    submit_xy=submit_xy,
                    anomaly_code=AnomalyCode.NONE,
                    reason=f"rejected:{rej_text}",
                    session_health=health,
                    audit_step_seq=rec_seq,
                )

            if receipt is None:
                dom_after = self._capture_dom_html((*self._selectors.ticket_receipt, *self._selectors.betslip_wrapper))
                unc_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT_UNCERTAIN",
                    action="submit_click",
                    selector=sub_sel,
                    element_text=submit_label,
                    click_xy=submit_xy,
                    expected_odds=prepared_leg.min_acceptable_odds,
                    observed_odds=live_odds,
                    stake_eur=prepared_leg.stake_eur,
                    outcome="uncertain",
                    error_code=AnomalyCode.UNCERTAIN.value,
                    error=f"receipt_timeout_after_{receipt_timeout_s}s",
                    before_screenshot=pre_submit_png,
                    after_screenshot=after_png,
                    dom_snapshot=dom_after,
                    mark_click=True,
                    meta={"zero_retry": True},
                )
                return SubmitLegResult(
                    status=AdapterSubmitStatus.UNCERTAIN,
                    bookmaker=self._bookmaker,
                    dry_run=False,
                    observed_at=self._now(now_ts),
                    observed_odds=live_odds,
                    storno_window_seconds=self.storno_window_seconds,
                    submit_selector=sub_sel,
                    submit_xy=submit_xy,
                    anomaly_code=AnomalyCode.UNCERTAIN,
                    reason="receipt_timeout_uncertain",
                    session_health=health,
                    audit_step_seq=unc_seq,
                )

            tid = receipt["ticket_id"]
            acc_stake_cents = receipt["accepted_stake_cents"]
            acc_odds = receipt["accepted_odds"]
            rec_status: TicketReadStatus = receipt["status"]
            rec_dom = receipt["outer_html"]
            if receipt.get("provider_receipts") and "observed_at" not in receipt:
                # The local observation can date an incident, never a provider decision.
                return SubmitLegResult(
                    status=AdapterSubmitStatus.UNCERTAIN, bookmaker=self._bookmaker, dry_run=False,
                    observed_at=self._now(now_ts), ticket_id=tid, accepted_stake_cents=acc_stake_cents,
                    provider_receipts=receipt["provider_receipts"], anomaly_code=AnomalyCode.UNCERTAIN,
                    reason="receipt_time_invalid")

            self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="SUBMIT_CONFIRMING",
                action="submit_click",
                selector=sub_sel,
                element_text=submit_label,
                click_xy=submit_xy,
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=acc_odds or live_odds,
                stake_eur=prepared_leg.stake_eur,
                ticket_id=tid,
                outcome="clicked",
                before_screenshot=pre_submit_png,
                after_screenshot=after_png,
                dom_snapshot=rec_dom,
                mark_click=True,
            )

            if rec_status == TicketReadStatus.REJECTED:
                rec_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT_REJECTED",
                    action="read_receipt",
                    selector=receipt["selector"],
                    element_text=receipt["text"],
                    expected_odds=prepared_leg.min_acceptable_odds,
                    observed_odds=acc_odds or live_odds,
                    stake_eur=prepared_leg.stake_eur,
                    ticket_id=tid,
                    outcome="rejected",
                    error=receipt["raw_status"] or "receipt_rejected",
                    after_screenshot=after_png,
                    dom_snapshot=rec_dom,
                )
                return SubmitLegResult(
                    status=AdapterSubmitStatus.REJECTED,
                    bookmaker=self._bookmaker,
                    dry_run=False,
                    observed_at=receipt.get("observed_at", self._now(now_ts)),
                    ticket_id=tid,
                    provider_receipts=receipt.get("provider_receipts", ()),
                    fixture=receipt.get("fixture"),
                    market_id=receipt.get("market_id"),
                    selection_id=receipt.get("selection_id"),
                    outcome=receipt.get("outcome"),
                    intent_id=receipt.get("intent_id"),
                    observed_odds=live_odds,
                    submit_selector=sub_sel,
                    submit_xy=submit_xy,
                    anomaly_code=AnomalyCode.NONE,
                    reason=f"receipt_rejected:{receipt['raw_status']}",
                    session_health=health,
                    audit_step_seq=rec_seq,
                )

            accepted_statuses = (TicketReadStatus.ACCEPTED, TicketReadStatus.OPEN)
            if (
                not tid
                or acc_stake_cents is None
                or acc_stake_cents <= 0
                or acc_odds is None
                or rec_status not in accepted_statuses
            ):
                rec_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT_UNCERTAIN",
                    action="read_receipt",
                    selector=receipt["selector"],
                    element_text=receipt["text"],
                    expected_odds=prepared_leg.min_acceptable_odds,
                    observed_odds=acc_odds or live_odds,
                    stake_eur=prepared_leg.stake_eur,
                    ticket_id=tid,
                    outcome="uncertain",
                    error_code=AnomalyCode.UNCERTAIN.value,
                    error=f"receipt_incomplete:tid={tid!r},stake={acc_stake_cents},odds={acc_odds},status={rec_status.value}",
                    after_screenshot=after_png,
                    dom_snapshot=rec_dom,
                )
                return SubmitLegResult(
                    status=AdapterSubmitStatus.UNCERTAIN,
                    bookmaker=self._bookmaker,
                    dry_run=False,
                    observed_at=self._now(now_ts),
                    ticket_id=tid,
                    fixture=receipt.get("fixture"),
                    market_id=receipt.get("market_id"),
                    selection_id=receipt.get("selection_id"),
                    outcome=receipt.get("outcome"),
                    observed_odds=acc_odds or live_odds,
                    storno_window_seconds=self.storno_window_seconds,
                    submit_selector=sub_sel,
                    submit_xy=submit_xy,
                    anomaly_code=AnomalyCode.UNCERTAIN,
                    reason="receipt_incomplete_or_ambiguous",
                    session_health=health,
                    audit_step_seq=rec_seq,
                )

            final_status = (
                AdapterSubmitStatus.CAPPED
                if acc_stake_cents < prepared_leg.stake_cents
                else AdapterSubmitStatus.ACCEPTED
            )
            rec_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="SUBMIT_ACCEPTED" if final_status == AdapterSubmitStatus.ACCEPTED else "SUBMIT_CAPPED",
                action="read_receipt",
                selector=receipt["selector"],
                element_text=receipt["text"],
                expected_odds=prepared_leg.min_acceptable_odds,
                observed_odds=acc_odds,
                stake_eur=acc_stake_cents // 100 if acc_stake_cents % 100 == 0 else None,
                stake_cents=acc_stake_cents,
                ticket_id=tid,
                outcome=final_status.value.lower(),
                after_screenshot=after_png,
                dom_snapshot=rec_dom,
                meta={
                    "accepted_stake_cents": acc_stake_cents,
                    "accepted_odds_below_shown": acc_odds < live_odds,
                    "storno_window_seconds": self.storno_window_seconds,
                },
            )
            return SubmitLegResult(
                status=final_status,
                bookmaker=self._bookmaker,
                dry_run=False,
                observed_at=receipt.get("observed_at", self._now(now_ts)),
                ticket_id=tid,
                accepted_stake_cents=acc_stake_cents,
                accepted_odds=acc_odds,
                observed_odds=live_odds,
                accepted_at=receipt.get("accepted_at"),
                provider_receipts=receipt.get("provider_receipts", ()),
                storno_activated=receipt.get("storno_activated"),
                fixture=receipt.get("fixture"),
                market_id=receipt.get("market_id"),
                selection_id=receipt.get("selection_id"),
                outcome=receipt.get("outcome"),
                intent_id=receipt.get("intent_id"),
                storno_window_seconds=self.storno_window_seconds,
                storno_deadline_at=receipt.get("ticket_storno_deadline_at"),
                submit_selector=sub_sel,
                submit_xy=submit_xy,
                anomaly_code=AnomalyCode.NONE,
                reason="accepted" if final_status == AdapterSubmitStatus.ACCEPTED else "accepted_capped",
                session_health=health,
                audit_step_seq=rec_seq,
            )
        except Exception as exc:
            after_exc_png = self._safe_screenshot()
            exc_dom = self._capture_dom_html((*self._selectors.ticket_receipt, *self._selectors.betslip_wrapper))
            unc_seq: Optional[int] = None
            try:
                unc_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="SUBMIT_UNCERTAIN",
                    action="submit_click",
                    selector=sub_sel,
                    element_text=submit_label,
                    click_xy=submit_xy,
                    expected_odds=prepared_leg.min_acceptable_odds,
                    observed_odds=live_odds,
                    stake_eur=prepared_leg.stake_eur,
                    outcome="uncertain",
                    error_code=AnomalyCode.UNCERTAIN.value,
                    error=f"post_click_poll_exception:{sanitize_text(str(exc))}",
                    before_screenshot=pre_submit_png,
                    after_screenshot=after_exc_png,
                    dom_snapshot=exc_dom,
                    mark_click=True,
                    meta={"zero_retry": True},
                )
            except Exception:
                unc_seq = None
            return SubmitLegResult(
                status=AdapterSubmitStatus.UNCERTAIN,
                bookmaker=self._bookmaker,
                dry_run=False,
                observed_at=self._now(now_ts),
                observed_odds=live_odds,
                storno_window_seconds=self.storno_window_seconds,
                submit_selector=sub_sel,
                submit_xy=submit_xy,
                anomaly_code=AnomalyCode.UNCERTAIN,
                reason=f"post_click_poll_exception:{sanitize_text(str(exc))}",
                session_health=health,
                audit_step_seq=unc_seq,
            )

    # ------------------------------------------------------------------
    # Ticket & ledger helpers
    # ------------------------------------------------------------------

    def _resolve_relative_url(self, target_url: Optional[str]) -> Optional[str]:
        if not target_url:
            return None
        if target_url.startswith(("http://", "https://")):
            return assert_safe_http_url(target_url)
        cur = self._driver.url
        if cur and cur.startswith(("http://", "https://")):
            return assert_safe_http_url(urljoin(cur, target_url))
        return None

    def _navigate_to_tickets_view(self, tickets_url: Optional[str]) -> tuple[Optional[NavigationResponse], Optional[str]]:
        explicit_url = self._resolve_relative_url(tickets_url or self._tickets_url)
        cur_url = self._driver.url
        if tickets_url is not None and explicit_url is not None:
            if cur_url == explicit_url:
                return NavigationResponse(url=cur_url), None
            resp = self._driver.goto(explicit_url)
            if resp.error_text:
                return resp, f"open_tickets_navigation_failed:{resp.error_text}"
            return resp, None
        # If already on tickets view or ticket rows are already rendered on the current page, avoid unnecessary reload.
        if (explicit_url is not None and cur_url == explicit_url) or any(
            any(el.is_visible() for el in self._driver.query_all(sel)) for sel in self._selectors.open_ticket_row
        ):
            return NavigationResponse(url=cur_url), None
        if self._selectors.open_tickets_nav:
            _nav_sel, nav_els = self._query_visible(self._selectors.open_tickets_nav)
            if len(nav_els) == 1:
                href = nav_els[0].get_attribute("href")
                if href and not href.strip().lower().startswith("javascript:"):
                    resolved = self._resolve_relative_url(href)
                    if resolved:
                        return self._driver.goto(resolved), None
                if uses_pilot_refund_contract(self._bookmaker):
                    return None, "refund_conflict"
                nav_els[0].click()
                self._driver.wait_ms(200)
                return NavigationResponse(url=self._driver.url), None
        if explicit_url is not None:
            resp = self._driver.goto(explicit_url)
            if resp.error_text:
                return resp, f"open_tickets_navigation_failed:{resp.error_text}"
            return resp, None
        return NavigationResponse(url=cur_url), None

    def _navigate_to_ledger_view(self, ledger_url: Optional[str]) -> bool:
        resolved_ledger = self._resolve_relative_url(ledger_url or self._ledger_url)
        if ledger_url is None and self._selectors.ledger_nav:
            _lnav_sel, lnav_els = self._query_visible(self._selectors.ledger_nav)
            if len(lnav_els) == 1:
                href = lnav_els[0].get_attribute("href")
                if href and not href.strip().lower().startswith("javascript:"):
                    resolved_href = self._resolve_relative_url(href)
                    if resolved_href:
                        self._driver.goto(resolved_href)
                        return True
                else:
                    if uses_pilot_refund_contract(self._bookmaker):
                        raise StornoConfirmationError("refund_conflict")
                    lnav_els[0].click()
                    self._driver.wait_ms(200)
                    return True
        if resolved_ledger is not None:
            self._driver.goto(resolved_ledger)
            return True
        return False

    def _find_scoped_storno_button(self, ticket_row: BrowserElement) -> tuple[Optional[str], list[BrowserElement]]:
        """Locate storno trigger strictly INSIDE the matched ticket row (NEVER page-wide)."""
        return self._query_visible(self._selectors.storno_button, container=ticket_row)

    def _is_selection_locked(
        self,
        *,
        market: str,
        selection: str,
        selection_id: Optional[str] = None,
        market_id: Optional[str] = None,
    ) -> bool:
        """Hook to distinguish an explicitly locked/suspended selection from a missing selector."""
        del market, selection, selection_id, market_id
        return False

    def _find_exact_ticket_rows(self, ticket_id: str, *, active_only: bool = False) -> tuple[Optional[str], list[BrowserElement]]:
        matched: list[BrowserElement] = []
        matched_sel: Optional[str] = None
        selectors = (*self._selectors.open_ticket_row, *self._selectors.ticket_receipt)
        if uses_pilot_refund_contract(self._bookmaker):
            union = ",".join(selectors)
            try:
                snapshots = refund_ticket_snapshots(self._driver, union, self._bookmaker, ticket_id)
                if active_only and len(snapshots) == 1 and not active_refund_ticket(*snapshots[0]):
                    raise StornoConfirmationError("refund_conflict")
                return union, [row for row, _ in snapshots]
            except Exception:
                return None, []
        for row_sel in selectors:
            els = self._driver.query_all(row_sel)
            if not els:
                continue
            for el in els:
                if any(el is prior for prior in matched):
                    continue
                if not el.is_visible():
                    continue
                attr_tid = _clean_ticket_id(el.get_attribute("data-ticket-id") or el.get_attribute("data-id"))
                if attr_tid is not None:
                    if attr_tid == ticket_id:
                        matched.append(el)
                        matched_sel = row_sel
                    continue
                sub_tid_raw = _first_element_text(el, TICKET_ID_SUBSELECTORS)
                sub_tid = _clean_ticket_id(sub_tid_raw)
                if sub_tid is not None:
                    if sub_tid == ticket_id or _contains_exact_ticket_id(sub_tid_raw, ticket_id):
                        matched.append(el)
                        matched_sel = row_sel
            if matched:
                break
        return matched_sel, matched

    def _extract_ticket_id_cancelled_proof(
        self,
        ticket_id: str,
        *,
        observed_at: float,
        require_present: bool = False,
        check_budget: Callable[[], None] | None = None,
    ) -> Optional[TicketIdCancelledProof]:
        if uses_pilot_refund_contract(self._bookmaker):
            union = ",".join((*self._selectors.open_ticket_row, *self._selectors.ticket_receipt))
            snapshots = refund_ticket_snapshots(self._driver, union, self._bookmaker, ticket_id,
                                                require_present=require_present, check_budget=check_budget)
            if not snapshots and not require_present:
                return None
            if len(snapshots) != 1:
                raise StornoConfirmationError("refund_conflict")
            row, attr = snapshots[0]
            # A pending or contradictory child must not be re-read as a
            # cancellation during the very same observation.
            visible_status = refund_field(row, TICKET_STATUS_SUBSELECTORS)
            if active_refund_ticket(row, attr, visible_status=visible_status):
                return None
            proof = self._pilot_cancelled_proof(row, attr, ticket_id, observed_at, visible_status)
            if proof is None:
                status = attr("data-ticket-status") or attr("data-status")
                if (parse_ticket_status(status) == TicketReadStatus.CANCELLED
                        and (not attr("data-cancelled-at") or not attr("data-evidence-type"))):
                    raise _IncompleteCancellation("refund_unbound")
                raise StornoConfirmationError("refund_conflict")
            return proof
        _row_sel, rows = self._find_exact_ticket_rows(ticket_id)
        if len(rows) != 1:
            return None
        row = rows[0]
        raw_status = (
            row.get_attribute("data-ticket-status")
            or row.get_attribute("data-status")
            or _first_element_text(row, TICKET_STATUS_SUBSELECTORS)
            or ""
        )
        status = parse_ticket_status(raw_status)
        if status != TicketReadStatus.CANCELLED:
            return None

        cancel_ref = (
            row.get_attribute("data-cancellation-ref")
            or row.get_attribute("data-storno-ref")
            or _first_element_text(row, CANCELLATION_REF_SUBSELECTORS)
        )
        if cancel_ref:
            cancel_ref = re.sub(
                r"^(?:ref|storno\s*ref|cancellation\s*ref)\s*[:#]?\s*",
                "",
                cancel_ref,
                flags=re.IGNORECASE,
            ).strip()
        if not cancel_ref:
            cancel_ref = f"cancel-status:{self._bookmaker}:{ticket_id}"

        cancelled_at = _parse_float_attr(row.get_attribute("data-cancelled-at"))
        if cancelled_at is None:
            cancelled_at = observed_at
        evidence_type = row.get_attribute("data-evidence-type") or "provider_ticket_cancelled"

        try:
            proof = TicketIdCancelledProof(
                ticket_id=ticket_id,
                bookmaker=self._bookmaker,
                cancellation_ref=cancel_ref,
                cancelled_at=cancelled_at,
                evidence_type=evidence_type,
                raw_status_text=raw_status,
                source_url=sanitize_text(self._driver.url),
            )
            proof.to_cancellation_proof()
            return proof
        except (ExecutionError, ValueError, TypeError):
            return None

    def _pilot_cancelled_proof(self, row, attr, ticket_id, observed_at, visible_status):
        raw_status = attr("data-ticket-status") or attr("data-status") or visible_status or ""
        if parse_ticket_status(raw_status) != TicketReadStatus.CANCELLED:
            return None
        return pilot_cancelled_proof(
            attr, ticket_id=ticket_id, bookmaker=self._bookmaker, observed_at=observed_at,
            raw_status=raw_status, page_url=sanitize_text(self._driver.url),
            visible_ticket=refund_field(row, TICKET_ID_SUBSELECTORS),
            visible_ref=refund_field(row, CANCELLATION_REF_SUBSELECTORS),
            visible_status=visible_status,
        )

    def _read_ledger_credit_proof(self, ticket_id: str, *, observed_at: float) -> Optional[LedgerCreditProof]:
        """Only pilot readers distinguish an absent row from a contradictory one."""
        if uses_pilot_refund_contract(self._bookmaker):
            return self._extract_ledger_credit_proof(ticket_id, observed_at=observed_at, strict=True)
        return self._extract_ledger_credit_proof(ticket_id, observed_at=observed_at)

    def _extract_ledger_credit_proof(
        self,
        ticket_id: str,
        *,
        observed_at: float,
        strict: bool = False,
    ) -> Optional[LedgerCreditProof]:
        if uses_pilot_refund_contract(self._bookmaker):
            return scan_refund_rows(
                self._driver, self._selectors,
                bookmaker=self._bookmaker, ticket_id=ticket_id, observed_at=observed_at,
                strict=strict,
            )
        for row_sel in self._selectors.ledger_credit_row:
            els = self._driver.query_all(row_sel)
            if not els:
                continue
            for row in els:
                if not row.is_visible():
                    continue
                raw_row_tid = row.get_attribute("data-ticket-id") or _first_element_text(
                    row, LEDGER_TICKET_ID_SUBSELECTORS
                )
                row_tid = _clean_ticket_id(raw_row_tid)
                desc = _first_element_text(row, LEDGER_DESCRIPTION_SUBSELECTORS) or _norm_text(row.inner_text())
                if row_tid is not None:
                    if row_tid != ticket_id:
                        continue
                else:
                    if not _contains_exact_ticket_id(desc, ticket_id):
                        continue

                entry_id = (
                    row.get_attribute("data-ledger-entry-id")
                    or row.get_attribute("data-entry-id")
                    or row.get_attribute("data-id")
                    or _first_element_text(row, LEDGER_ENTRY_ID_SUBSELECTORS)
                )
                if not entry_id:
                    continue
                entry_id = re.sub(
                    r"^(?:entry|ledger\s*id|tx|id|#)\s*[:#]?\s*", "", entry_id, flags=re.IGNORECASE
                ).strip()
                if not entry_id:
                    continue

                amt_txt = _first_element_text(row, LEDGER_AMOUNT_SUBSELECTORS)
                if _is_ledger_debit_row(row, desc, amt_txt):
                    continue

                refunded_cents = _parse_int_attr(
                    row.get_attribute("data-refunded-cents") or row.get_attribute("data-amount-cents")
                )
                if refunded_cents is None:
                    refunded_cents = parse_eur_cents(amt_txt)
                if refunded_cents is None or refunded_cents <= 0:
                    continue

                confirmed_at = _parse_float_attr(row.get_attribute("data-confirmed-at"))
                if confirmed_at is None:
                    confirmed_at = observed_at
                source = row.get_attribute("data-ledger-source") or "ledger_credit"
                currency = row.get_attribute("data-currency") or "EUR"
                try:
                    proof = LedgerCreditProof(
                        ticket_id=row_tid if row_tid is not None else ticket_id,
                        bookmaker=self._bookmaker,
                        ledger_entry_id=entry_id,
                        refunded_cents=refunded_cents,
                        confirmed_at=confirmed_at,
                        currency=currency,
                        source=source,
                        raw_description=sanitize_text(desc),
                    )
                    proof.to_ledger_refund_confirmation()
                    return proof
                except (ExecutionError, ValueError, TypeError):
                    continue
        return None

    def _extract_balance_delta_cents(
        self,
        pre_balance_minor: Optional[int],
        post_balance_minor: Optional[int],
    ) -> Optional[int]:
        for sel in BALANCE_DELTA_SELECTORS:
            els = self._driver.query_all(sel)
            for el in els:
                if not el.is_visible():
                    continue
                val = _parse_int_attr(el.get_attribute("data-balance-delta-cents"))
                if val is not None:
                    return val
                parsed = parse_eur_cents(el.inner_text())
                if parsed is not None:
                    return parsed
        if pre_balance_minor is not None and post_balance_minor is not None and post_balance_minor != pre_balance_minor:
            return post_balance_minor - pre_balance_minor
        return None

    # ------------------------------------------------------------------
    # 4. cancel_leg_online() + Dual-Proof Cancellation Verification
    # ------------------------------------------------------------------

    @_hit_proof_scope
    def cancel_leg_online(
        self,
        ticket_id: str | CancelTicketRequest,
        *,
        accepted_at: Optional[float] = None,
        placed_at: Optional[float] = None,
        expected_refund_cents: Optional[int] = None,
        expected_stake_cents: Optional[int] = None,
        expected_stake_eur: Optional[int] = None,
        event_start_at: Optional[float] = None,
        requested_at: Optional[float] = None,
        ticket_storno_deadline_at: Optional[float] = None,
        tickets_url: Optional[str] = None,
        ledger_url: Optional[str] = None,
        dry_run: bool = True,
        pilot_guard: Optional[PilotArmGuard] = None,
        confirm_timeout_s: float = 15.0,
        audit: Any = None,
        leg: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> StornoResult:
        """Perform online storno for ``ticket_id`` with strict dual-proof verification (default ``dry_run=True``)."""
        if type(dry_run) is not bool:
            raise TypeError("cancel_leg_online(dry_run=...) must be a strict bool")

        # A request timestamp still governs the existing window checks. A receipt
        # read after the action needs its own observation from the adapter clock.
        observation_override = now_ts
        _check_refund_times(self._bookmaker, accepted_at, placed_at)
        raw_ticket_id: Any = ticket_id
        if not isinstance(ticket_id, str) and hasattr(ticket_id, "ticket_id"):
            req_bm = getattr(ticket_id, "bookmaker", None)
            if req_bm is not None and canonical_bookmaker(str(req_bm)) != self._bookmaker:
                raise ValueError(
                    f"CancelTicketRequest.bookmaker={req_bm!r} != adapter bookmaker={self._bookmaker!r}"
                )
            raw_ticket_id = getattr(ticket_id, "ticket_id", None)
            req_exp_refund = getattr(ticket_id, "expected_refund_cents", None)
            if req_exp_refund is not None:
                if expected_refund_cents is not None and expected_refund_cents != req_exp_refund:
                    raise ValueError("CancelTicketRequest.expected_refund_cents disagrees with kwarg expected_refund_cents")
                expected_refund_cents = req_exp_refund
            req_acc = getattr(ticket_id, "accepted_at", None)
            if req_acc is None:
                req_acc = getattr(ticket_id, "placed_at", None)
            if req_acc is not None:
                _check_refund_times(self._bookmaker, req_acc)
                if accepted_at is not None and float(accepted_at) != float(req_acc):
                    raise ValueError("CancelTicketRequest.accepted_at disagrees with kwarg accepted_at")
                accepted_at = float(req_acc)
            req_ev_start = getattr(ticket_id, "event_start_at", None)
            if req_ev_start is not None:
                event_start_at = req_ev_start if event_start_at is None else min(req_ev_start, event_start_at)
            req_limit = getattr(ticket_id, "ticket_storno_deadline_at", None)
            if req_limit is not None:
                ticket_storno_deadline_at = (req_limit if ticket_storno_deadline_at is None
                                             else min(req_limit, ticket_storno_deadline_at))
            req_ts = getattr(ticket_id, "requested_at", None)
            if req_ts is not None:
                requested_at = req_ts if requested_at is None else max(req_ts, requested_at)
                if dry_run and now_ts is None:
                    now_ts = float(req_ts)
                    if not uses_pilot_refund_contract(self._bookmaker):
                        observation_override = now_ts
            req_meta = getattr(ticket_id, "metadata", None)
            if isinstance(req_meta, Mapping):
                if tickets_url is None and req_meta.get("tickets_url"):
                    tickets_url = str(req_meta["tickets_url"])
                if ledger_url is None and req_meta.get("ledger_url"):
                    ledger_url = str(req_meta["ledger_url"])

        if accepted_at is not None and placed_at is not None and float(accepted_at) != float(placed_at):
            raise ValueError("accepted_at and placed_at disagree")
        eff_accepted_at_arg: Optional[float] = (
            float(accepted_at) if accepted_at is not None else (float(placed_at) if placed_at is not None else None)
        )

        entered = time.monotonic()
        now = self._now(now_ts)
        eff_audit = self._resolve_audit(audit)
        clean_tid = _refund_ticket_id(raw_ticket_id, self._bookmaker)
        if not clean_tid:
            raise ValueError("ticket_id must be a non-empty string")

        exp_refund_cents = _resolve_expected_refund_cents(
            expected_refund_cents=expected_refund_cents,
            expected_stake_cents=expected_stake_cents,
            expected_stake_eur=expected_stake_eur,
        )

        # 1. Enforce bookmaker storno window metadata (FortunaSK: 600s, NikeSK: 300s).
        if not self._storno_rule.is_verified_online_cancellable:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO",
                action="error",
                ticket_id=clean_tid,
                outcome="storno_unsupported",
                error_code=AnomalyCode.STORNO_FAILED.value,
                error=f"{self._bookmaker} does not support verified online storno",
            )
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=now,
                storno_window_seconds=self.storno_window_seconds,
                anomaly_code=AnomalyCode.STORNO_FAILED,
                reason="online_storno_unsupported",
                audit_step_seq=seq,
            )

        deadline = ticket_storno_deadline_at
        if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)
                                     or eff_accepted_at_arg is None):
            raise ValueError("Invalid ticket cancellation limit")
        if eff_accepted_at_arg is not None:
            win_status = evaluate_storno_window(
                self._bookmaker,
                eff_accepted_at_arg,
                now,
                event_start_at=event_start_at,
            )
            # Evaluate the book's window independently: an explicit ticket
            # deadline in evaluate_storno_window would override its hard cap.
            if win_status.deadline_at is not None:
                deadline = win_status.deadline_at if deadline is None else min(deadline, win_status.deadline_at)
            ordered = requested_at is None or eff_accepted_at_arg <= requested_at <= now
            if not ordered or not win_status.eligible or deadline is None or now >= deadline:
                reason = "storno_clock_rollback" if not ordered else (win_status.reason or "storno_window_expired")
                code = (AnomalyCode.STORNO_WINDOW_EXPIRED if reason in ("storno_window_expired", "event_already_started")
                        else AnomalyCode.STORNO_FAILED)
                remaining = max(0., deadline - now) if deadline is not None and math.isfinite(now) else None
                seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="STORNO",
                    action="error",
                    ticket_id=clean_tid,
                    outcome=reason,
                    error_code=code.value,
                    error=reason,
                    meta={"remaining_sec": remaining, "window_seconds": self.storno_window_seconds,
                          "zero_storno_click": True, "zero_retry": True},
                )
                return StornoResult(
                    status=StornoStatus.STORNO_FAILED,
                    bookmaker=self._bookmaker,
                    ticket_id=clean_tid,
                    dry_run=dry_run,
                    verified=False,
                    observed_at=now,
                    storno_window_seconds=self.storno_window_seconds,
                    anomaly_code=code,
                    reason=reason,
                    audit_step_seq=seq,
                )

        # 2. Strict master pilot lock gate BEFORE any live storno click when dry_run=False.
        if not dry_run:
            guard = pilot_guard if pilot_guard is not None else self._pilot_guard
            try:
                guard.assert_armed(
                    bookmaker=self._bookmaker,
                    operation="cancel_leg_online",
                    stake_eur=exp_refund_cents // 100 if (exp_refund_cents and exp_refund_cents % 100 == 0) else None,
                    now_ts=now,
                )
            except (PilotLockError, KillSwitchEngagedError) as exc:
                self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="STORNO",
                    action="error",
                    ticket_id=clean_tid,
                    outcome="pilot_lock_refused",
                    error_code=AnomalyCode.OPERATOR_EMERGENCY_STOP.value,
                    error=str(exc),
                )
                raise

        # 3. Open "Moje tikety" / open tickets view and check session health.
        nav_resp, nav_err = self._navigate_to_tickets_view(tickets_url)
        tickets_png = self._safe_screenshot()
        tickets_dom = self._capture_dom_html(self._selectors.open_ticket_row)
        open_seq = self._record_audit(
            audit=eff_audit,
            leg=leg,
            state="STORNO",
            action="open_tickets",
            ticket_id=clean_tid,
            outcome="ok" if nav_err is None else "navigation_error",
            error_code=None if nav_err is None else AnomalyCode.PROXY_ERROR.value,
            error=nav_err,
            after_screenshot=tickets_png,
            dom_snapshot=tickets_dom,
        )
        if nav_err is not None:
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                anomaly_code=AnomalyCode.PROXY_ERROR,
                reason=nav_err,
                audit_step_seq=open_seq,
            )

        health = self.check_session_health(
            response_meta=nav_resp.to_response_meta() if nav_resp is not None else None,
            observed_at=self._now(now_ts),
            record_audit=True,
            state="STORNO",
            audit=eff_audit,
            leg=leg,
        )
        if not health.healthy:
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                anomaly_code=health.anomaly_code,
                reason=f"session_unhealthy:{health.status.value}:{health.detail}",
                session_health=health,
                audit_step_seq=health.audit_step_seq,
            )
        pre_balance_minor = health.balance_minor

        # 4. Locate exact ticket_id row (fail closed if missing or ambiguous!).
        pilot = uses_pilot_refund_contract(self._bookmaker)
        if pilot:
            row_sel, rows = self._find_exact_ticket_rows(clean_tid, active_only=True)
        else:
            row_sel, rows = self._find_exact_ticket_rows(clean_tid)
        if len(rows) == 0:
            missing = "refund_conflict" if row_sel is None and pilot else "ticket_not_found"
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO",
                action="error",
                selector=row_sel,
                ticket_id=clean_tid,
                outcome=missing,
                error_code=AnomalyCode.STORNO_FAILED.value,
                error=missing,
                codes_only=pilot,
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=self._capture_dom_html(self._selectors.open_ticket_row),
            )
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                anomaly_code=AnomalyCode.STORNO_FAILED,
                reason=missing,
                session_health=health,
                audit_step_seq=seq,
            )
        if len(rows) > 1:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO",
                action="error",
                selector=row_sel,
                ticket_id=clean_tid,
                outcome="ticket_row_ambiguous",
                error_code=AnomalyCode.STORNO_FAILED.value,
                error=f"found {len(rows)} rows matching ticket_id {clean_tid!r}",
                after_screenshot=self._safe_screenshot(),
            )
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                anomaly_code=AnomalyCode.STORNO_FAILED,
                reason=f"ticket_row_ambiguous:{len(rows)}",
                session_health=health,
                audit_step_seq=seq,
            )

        ticket_row = rows[0]
        row_dom = ticket_row.outer_html()

        row_stake_cents = _parse_int_attr(ticket_row.get_attribute("data-stake-cents"))
        if row_stake_cents is None:
            raw_row_stake = ticket_row.get_attribute("data-stake") or _first_element_text(
                ticket_row, TICKET_STAKE_SUBSELECTORS
            )
            row_stake_cents = parse_eur_cents(raw_row_stake)
        if (not uses_pilot_refund_contract(self._bookmaker) and exp_refund_cents is None
                and row_stake_cents is not None and row_stake_cents > 0):
            exp_refund_cents = row_stake_cents

        countdown_txt = _first_element_text(ticket_row, self._selectors.storno_countdown)
        remaining_sec = parse_countdown_seconds(countdown_txt)
        if remaining_sec is not None and remaining_sec <= 0:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO",
                action="error",
                selector=row_sel,
                element_text=countdown_txt,
                ticket_id=clean_tid,
                outcome="storno_window_expired",
                error_code=AnomalyCode.STORNO_WINDOW_EXPIRED.value,
                error=f"ticket_row_countdown_expired:{countdown_txt!r}",
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=row_dom,
            )
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                anomaly_code=AnomalyCode.STORNO_WINDOW_EXPIRED,
                reason="storno_window_expired",
                session_health=health,
                audit_step_seq=seq,
            )

        storno_sel, storno_btns = self._find_scoped_storno_button(ticket_row)
        if len(storno_btns) != 1 or not storno_btns[0].is_enabled():
            fail_reason = (
                "storno_button_not_found"
                if len(storno_btns) == 0
                else (f"storno_button_ambiguous:{len(storno_btns)}" if len(storno_btns) > 1 else "storno_button_disabled")
            )
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO",
                action="error",
                selector=storno_sel or row_sel,
                ticket_id=clean_tid,
                outcome="storno_unavailable",
                error_code=AnomalyCode.STORNO_FAILED.value,
                error=fail_reason,
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=row_dom,
            )
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                storno_selector=storno_sel,
                anomaly_code=AnomalyCode.STORNO_FAILED,
                reason=fail_reason,
                session_health=health,
                audit_step_seq=seq,
            )

        storno_btn = storno_btns[0]
        storno_xy, storno_xy_err = self._prepare_click_target(storno_btn)
        if storno_xy_err is not None or storno_xy is None:
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO",
                action="storno_click",
                selector=storno_sel,
                ticket_id=clean_tid,
                outcome="hit_target_blocked" if (storno_xy_err or "").startswith("hit_target_blocked") else "storno_unavailable",
                error_code=AnomalyCode.STORNO_FAILED.value,
                error=storno_xy_err,
                after_screenshot=self._safe_screenshot(),
                dom_snapshot=row_dom,
                meta={**self._occlusion_meta(selector=storno_sel), "zero_storno_click": True},
            )
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=dry_run,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                storno_selector=storno_sel,
                anomaly_code=AnomalyCode.STORNO_FAILED,
                reason=f"storno_button_unclickable:{storno_xy_err}",
                session_health=health,
                audit_step_seq=seq,
            )

        storno_label = _norm_text(storno_btn.inner_text())
        before_storno_png = self._safe_screenshot()

        # 5. DRY RUN HALT: log exact storno button (x, y) and STOP without clicking!
        if dry_run:
            halt_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO_DRY_RUN",
                action="dry_run_halt",
                selector=storno_sel,
                element_text=storno_label,
                click_xy=storno_xy,
                ticket_id=clean_tid,
                outcome="dry_run_halt",
                before_screenshot=before_storno_png,
                dom_snapshot=row_dom,
                mark_click=True,
                meta={"dry_run": True, "zero_storno_click": True},
            )
            return StornoResult(
                status=StornoStatus.DRY_RUN_HALT,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=True,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                storno_selector=storno_sel,
                storno_xy=storno_xy,
                anomaly_code=AnomalyCode.NONE,
                reason="dry_run_halt_before_storno_click",
                session_health=health,
                audit_step_seq=halt_seq,
            )

        # 6. LIVE STORNO: click storno trigger ONCE (ZERO blind retry!).
        pre_storno_alerts = self._snapshot_visible_alert_texts()
        click_timeout_ms = max(1000, min(int(confirm_timeout_s * 1000), 10000))
        last_wall = now

        def click_budget(button: BrowserElement, *, confirm: bool, selector: Optional[str],
                         before: Optional[bytes], phase_until: float | None = None,
                         failed_at: tuple[float, float] | None = None) -> int | StornoResult:
            """Check after the screenshot. Only a blocked first press proves zero clicks."""
            nonlocal last_wall
            if deadline is None:
                return click_timeout_ms
            # A captured failure is for audit only; it must never bind a button.
            current, mono = failed_at or (self._now(now_ts), time.monotonic())
            remaining = max(0., min(deadline - max(last_wall, current), deadline - now - (mono - entered)))
            if phase_until is not None:
                remaining = min(remaining, max(0., phase_until - mono))
            budget = min(click_timeout_ms, int(remaining * 1000))
            if not math.isfinite(current) or current < last_wall:
                reason = "storno_clock_rollback"
            elif failed_at is not None or budget <= 0:
                reason = "storno_window_expired"
            else:
                last_wall = current
                if not isinstance(button, (PlaywrightElement, ActiveCdpElement)):
                    return budget
                # The pinned target also rejects late events during hover and dispatch.
                try:
                    if button.bind_storno_deadline(deadline, budget) is True:
                        return budget
                    reason = "storno_target_unverified"
                except Exception:
                    reason = "storno_deadline_bind_error"

            code = AnomalyCode.STORNO_FAILED
            if confirm:
                code = AnomalyCode.UNCERTAIN
            elif reason == "storno_window_expired":
                code = AnomalyCode.STORNO_WINDOW_EXPIRED
            seq = self._record_audit(
                audit=eff_audit, leg=leg, state="STORNO_UNCERTAIN" if confirm else "STORNO",
                action="storno_confirm" if confirm else "storno_click", selector=selector,
                ticket_id=clean_tid, outcome="uncertain" if confirm else reason,
                error_code=code.value, error=reason, before_screenshot=before,
                meta={"remaining_sec": remaining, "zero_storno_click": not confirm,
                      "zero_retry": True, "dual_proof_confirmed": False},
            )
            return StornoResult(
                status=StornoStatus.UNCERTAIN if confirm else StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker, ticket_id=clean_tid, dry_run=False, verified=False,
                observed_at=current if math.isfinite(current) else last_wall,
                storno_window_seconds=self.storno_window_seconds, storno_selector=storno_sel,
                anomaly_code=code, reason=reason, session_health=health, audit_step_seq=seq,
            )

        trigger_ms = click_budget(storno_btn, confirm=False, selector=storno_sel, before=before_storno_png)
        if isinstance(trigger_ms, StornoResult):
            return trigger_ms
        try:
            storno_btn.click(timeout_ms=trigger_ms)
        except ElementClickInterceptedError as exc:
            after_err_png = self._safe_screenshot()
            seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO",
                action="storno_click",
                selector=storno_sel,
                element_text=storno_label,
                click_xy=storno_xy,
                ticket_id=clean_tid,
                outcome="hit_target_blocked",
                error_code=AnomalyCode.STORNO_FAILED.value,
                error=sanitize_text(str(exc)),
                before_screenshot=before_storno_png,
                after_screenshot=after_err_png,
                meta={**self._occlusion_meta(selector=storno_sel, exc=exc), "zero_storno_click": True},
            )
            return StornoResult(
                status=StornoStatus.STORNO_FAILED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=False,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                storno_selector=storno_sel,
                storno_xy=storno_xy,
                anomaly_code=AnomalyCode.STORNO_FAILED,
                reason=f"hit_target_blocked:{sanitize_text(str(exc))}",
                session_health=health,
                audit_step_seq=seq,
            )
        except Exception as exc:
            after_err_png = self._safe_screenshot()
            unc_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO_UNCERTAIN",
                action="storno_click",
                selector=storno_sel,
                element_text=storno_label,
                click_xy=storno_xy,
                ticket_id=clean_tid,
                outcome="uncertain",
                error_code=AnomalyCode.UNCERTAIN.value,
                error=f"storno_click_exception:{sanitize_text(str(exc))}",
                before_screenshot=before_storno_png,
                after_screenshot=after_err_png,
                dom_snapshot=self._capture_dom_html(self._selectors.open_ticket_row),
                mark_click=True,
                meta={"zero_retry": True, "dual_proof_confirmed": False},
            )
            return StornoResult(
                status=StornoStatus.UNCERTAIN,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=False,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                storno_selector=storno_sel,
                storno_xy=storno_xy,
                anomaly_code=AnomalyCode.UNCERTAIN,
                reason=f"storno_click_exception_uncertain:{sanitize_text(str(exc))}",
                session_health=health,
                audit_step_seq=unc_seq,
            )

        # Wrap ALL post-click polling, confirmation, ledger navigation, and verification
        # in try/except Exception -> return UNCERTAIN with forensic audit step and ZERO retry!
        try:
            self._driver.wait_ms(150)
            after_trigger_png = self._safe_screenshot()
            self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO_CLICKED",
                action="storno_click",
                selector=storno_sel,
                element_text=storno_label,
                click_xy=storno_xy,
                ticket_id=clean_tid,
                outcome="clicked",
                before_screenshot=before_storno_png,
                after_screenshot=after_trigger_png,
                dom_snapshot=self._capture_dom_html((*self._selectors.storno_confirm_button, *self._selectors.open_ticket_row)),
                mark_click=True,
            )

            refreshes = 0
            failed_observation: tuple[float, float] | None = None

            def check_observation_budget(until: float) -> float:
                nonlocal last_wall, failed_observation
                current = self._now(now_ts)
                mono = time.monotonic()
                if deadline is None:
                    raise BrowserDriverError("storno_observation_unresolved")
                ticket_remaining = min(deadline - current, deadline - now - (mono - entered))
                remaining = min(until - mono, ticket_remaining)
                rollback = not math.isfinite(current) or current < last_wall
                if rollback or ticket_remaining <= 0 or remaining <= 0:
                    # Nested readers sanitize exceptions. Preserve the failing
                    # clocks locally; a later wall reading may already recover.
                    failed_observation = failed_observation or (current, mono)
                    if not rollback and ticket_remaining <= 0:
                        raise _StornoWindowExpired()
                    raise BrowserDriverError("storno_observation_unresolved")
                last_wall = current
                return remaining

            def observe(until: float, read: Callable):
                """Discard an entire incomplete observation. No actions in read()."""
                nonlocal refreshes
                if not pilot:
                    return read()
                while True:
                    if refreshes:
                        check_observation_budget(until)
                    try:
                        result = read()
                    except RefundAlertDetached:
                        raise StornoConfirmationError("refund_conflict") from None
                    except (RefundNodeDetached, RefundRowsEmpty):
                        if refreshes >= 2 or deadline is None:
                            raise BrowserDriverError("storno_observation_unresolved") from None
                        refreshes += 1
                        remaining = check_observation_budget(until)
                        self._driver.wait_ms(int(min(self._poll_interval_s, remaining) * 1000))
                        continue
                    if refreshes:
                        check_observation_budget(until)
                    return result

            def read_ticket(until: float, *, require_present: bool = False):
                if not pilot:
                    return self._extract_ticket_id_cancelled_proof(clean_tid, observed_at=self._now(observation_override))

                def check_row():
                    if deadline is not None:
                        check_observation_budget(until)
                    elif time.monotonic() >= until:
                        raise BrowserDriverError("storno_observation_unresolved")

                return self._extract_ticket_id_cancelled_proof(
                    clean_tid, observed_at=self._now(observation_override), require_present=require_present,
                    check_budget=check_row,
                )

            def rejection(until: float):
                return self._inspect_error_banner(
                    self._selectors.storno_error_banner, self._selectors.storno_reject_patterns,
                    pre_click_alerts=pre_storno_alerts, strict_refund=pilot,
                    check_budget=(lambda: check_observation_budget(until)) if pilot and deadline is not None else None,
                )

            def clear_view(until: float):
                if pilot:
                    require_clear_refund_view(
                        self._driver, self._selectors,
                        (lambda: check_observation_budget(until)) if deadline is not None else None,
                    )

            def check_session():
                fresh = self.check_session_health(observed_at=self._now(now_ts), record_audit=False)
                if not fresh.healthy:
                    raise BrowserDriverError("storno_session_unverified")

            def recheck_arm():
                guard.assert_armed(
                    bookmaker=self._bookmaker, operation="cancel_leg_online",
                    stake_eur=exp_refund_cents // 100 if exp_refund_cents and exp_refund_cents % 100 == 0 else None,
                    now_ts=self._now(now_ts),
                )

            # 7. Handle confirmation modal if present (click confirmation ONCE; ZERO retry!).
            observed_rejection = None
            if self._selectors.storno_confirm_button:
                conf_deadline = time.monotonic() + min(3.0, float(confirm_timeout_s))
                conf_sel = ",".join(self._selectors.storno_confirm_button)
                target: _ConfirmationTarget | None = None
                binding_required = False

                def visible_confirmations() -> list[BrowserElement]:
                    nonlocal target
                    # CSS union deduplicates DOM nodes; in-memory drivers can repeat the same wrapper.
                    visible = []
                    nodes = refund_nodes(self._driver, conf_sel) if pilot else self._driver.query_all(conf_sel)
                    for el in nodes:
                        try:
                            shown = refund_visible(el) if pilot else el.is_visible()
                        except RefundNodeDetached:
                            # Keep only identity for comparison. An unreadable
                            # first candidate cannot authorize its replacement.
                            if target is None:
                                target = _ConfirmationTarget(visible[0] if visible else el)
                            raise
                        if shown and not any(el is prior for prior in visible):
                            visible.append(el)
                            if len(visible) == 2:
                                break
                    return visible

                def bind_confirmation(button, *, final=False):
                    nonlocal target, binding_required
                    changed = target is not None and not target.matches(button)
                    if changed and (final or not refreshes):
                        raise BrowserDriverError("storno_confirm_target_changed")
                    if target is None or changed:
                        target = _ConfirmationTarget(button)
                    # A different control cannot inherit the original trigger's
                    # authority. It needs its own explicit, exact ticket binding.
                    binding_required |= changed
                    attr = refund_attributes(button)
                    tid = attr("data-ticket-id")
                    # Remember an explicit binding even if a subsequent child
                    # read detaches while this same control is being updated.
                    binding_required |= tid is not None
                    if ((binding_required and tid != clean_tid) or tid not in (None, clean_tid)
                            or attr("data-id") not in (None, clean_tid)
                            or attr("data-bookmaker") not in (None, self._bookmaker)
                            or refund_field(button, TICKET_ID_SUBSELECTORS) not in (None, clean_tid)
                            or attr("disabled") is not None or (attr("aria-disabled") or "").strip().lower() == "true"):
                        raise BrowserDriverError("storno_confirm_target_unverified")
                    return _norm_text(refund_text(button, inner=True))

                def read_confirmation():
                    candidates = visible_confirmations()
                    if len(candidates) > 1 or (candidates and not pilot):
                        return candidates, "", True, None
                    label = bind_confirmation(candidates[0]) if candidates else ""
                    if refreshes:
                        check_session()
                        recheck_arm()
                        check_observation_budget(conf_deadline)
                    error = rejection(conf_deadline)
                    if error and candidates:
                        raise StornoConfirmationError("refund_conflict")
                    if error:
                        return [], "", True, error
                    proof = read_ticket(conf_deadline, require_present=bool(candidates))
                    if proof is not None and candidates:
                        raise StornoConfirmationError("refund_conflict")
                    return candidates, label, bool(candidates or proof), None

                conf_els: list[BrowserElement] = []
                while time.monotonic() < conf_deadline:
                    conf_els, conf_label, done, observed_rejection = observe(conf_deadline, read_confirmation)
                    if done:
                        break
                    self._driver.wait_ms(int(self._poll_interval_s * 1000))
                else:
                    if refreshes:
                        raise BrowserDriverError("storno_observation_unresolved")

                if len(conf_els) > 1:
                    unc_seq = self._record_audit(
                        audit=eff_audit,
                        leg=leg,
                        state="STORNO_UNCERTAIN",
                        action="storno_confirm",
                        selector=conf_sel,
                        ticket_id=clean_tid,
                        outcome="uncertain",
                        error_code=AnomalyCode.UNCERTAIN.value,
                        error=f"storno_confirm_ambiguous:{len(conf_els)}",
                        after_screenshot=self._safe_screenshot(),
                        meta={"zero_retry": True, "dual_proof_confirmed": False},
                    )
                    return StornoResult(
                        status=StornoStatus.UNCERTAIN,
                        bookmaker=self._bookmaker,
                        ticket_id=clean_tid,
                        dry_run=False,
                        verified=False,
                        observed_at=self._now(now_ts),
                        storno_window_seconds=self.storno_window_seconds,
                        storno_selector=storno_sel,
                        storno_xy=storno_xy,
                        anomaly_code=AnomalyCode.UNCERTAIN,
                        reason=f"storno_confirm_ambiguous:{len(conf_els)}",
                        session_health=health,
                        audit_step_seq=unc_seq,
                    )
                if len(conf_els) == 1:
                    if pilot and deadline is not None:
                        check_observation_budget(conf_deadline)
                    conf_btn = conf_els[0]
                    conf_xy, conf_xy_err = self._prepare_click_target(conf_btn)
                    if conf_xy_err is not None or conf_xy is None:
                        unc_seq = self._record_audit(
                            audit=eff_audit,
                            leg=leg,
                            state="STORNO_UNCERTAIN",
                            action="storno_confirm",
                            selector=conf_sel,
                            ticket_id=clean_tid,
                            outcome="uncertain",
                            error_code=AnomalyCode.UNCERTAIN.value,
                            error=f"storno_confirm_unclickable:{conf_xy_err}",
                            after_screenshot=self._safe_screenshot(),
                            meta={**self._occlusion_meta(selector=conf_sel), "zero_retry": True, "dual_proof_confirmed": False},
                        )
                        return StornoResult(
                            status=StornoStatus.UNCERTAIN,
                            bookmaker=self._bookmaker,
                            ticket_id=clean_tid,
                            dry_run=False,
                            verified=False,
                            observed_at=self._now(now_ts),
                            storno_window_seconds=self.storno_window_seconds,
                            storno_selector=storno_sel,
                            storno_xy=storno_xy,
                            anomaly_code=AnomalyCode.UNCERTAIN,
                            reason=f"storno_confirm_unclickable:{conf_xy_err}",
                            session_health=health,
                            audit_step_seq=unc_seq,
                        )
                    if not pilot:
                        conf_label = _norm_text(conf_btn.inner_text())
                    before_conf_png = self._safe_screenshot()
                    dispatching = False
                    late_hit = None
                    try:
                        # The prepared target is now fixed. Even a typed
                        # detachment here is terminal; never re-prepare it.
                        if refreshes:
                            check_session()
                            if read_ticket(conf_deadline, require_present=True) is not None:
                                raise BrowserDriverError("storno_confirm_target_unverified")
                        # The slot may have filled during the ticket read or target preparation.
                        if pilot and rejection(conf_deadline):
                            raise BrowserDriverError("storno_confirm_target_unverified")
                        clear_view(conf_deadline)
                        if refreshes:
                            recheck_arm()
                        current = visible_confirmations()
                        if len(current) != 1:
                            raise BrowserDriverError(f"storno_confirm_changed:{len(current)}")
                        # Never adopt the new wrapper. PW revalidates the original union locator
                        # against its pinned node; CDP additionally needs membership by node ID.
                        if pilot:
                            same = bind_confirmation(current[0], final=True) == conf_label
                        elif isinstance(conf_btn, ActiveCdpElement):
                            same = isinstance(current[0], ActiveCdpElement) and current[0]._node_id == conf_btn._node_id
                        else:
                            same = isinstance(conf_btn, PlaywrightElement) or current[0] is conf_btn
                        if not same:
                            raise BrowserDriverError("storno_confirm_target_changed")
                        if self._assert_hit_target_safe(conf_btn) is not None:
                            # Only this check resets and captures the post-screenshot interception.
                            late_hit = self._last_hit_error
                            raise BrowserDriverError("storno_confirm_target_changed")
                        confirm_ms = click_budget(conf_btn, confirm=True, selector=conf_sel, before=before_conf_png,
                                                  phase_until=conf_deadline if pilot else None)
                        if isinstance(confirm_ms, StornoResult):
                            return confirm_ms
                        if pilot and time.monotonic() >= conf_deadline:
                            raise BrowserDriverError("storno_confirmation_timeout")
                        dispatching = True
                        conf_btn.click(timeout_ms=confirm_ms)
                    except Exception as exc:
                        # The trigger was already pressed, even if confirmation was intercepted before dispatch.
                        if not dispatching and failed_observation is not None:
                            failure = click_budget(conf_btn, confirm=True, selector=conf_sel, before=before_conf_png,
                                                   phase_until=conf_deadline, failed_at=failed_observation)
                            if isinstance(failure, StornoResult):
                                return failure
                        intercepted = isinstance(exc, ElementClickInterceptedError)
                        if not dispatching:
                            exc = BrowserDriverError("storno_confirm_target_unverified")
                        meta = {"zero_retry": True, "dual_proof_confirmed": False}
                        if intercepted:
                            meta.update(self._occlusion_meta(selector=conf_sel, exc=exc))
                        elif not dispatching and isinstance(late_hit, ElementClickInterceptedError):
                            meta.update(self._occlusion_meta(selector=conf_sel, exc=late_hit))
                        after_conf_err_png = self._safe_screenshot()
                        unc_seq = self._record_audit(
                            audit=eff_audit,
                            leg=leg,
                            state="STORNO_UNCERTAIN",
                            action="storno_confirm",
                            selector=conf_sel,
                            element_text=conf_label,
                            click_xy=conf_xy,
                            ticket_id=clean_tid,
                            outcome="uncertain",
                            error_code=AnomalyCode.UNCERTAIN.value,
                            error=f"storno_confirm_exception:{sanitize_text(str(exc))}",
                            before_screenshot=before_conf_png,
                            after_screenshot=after_conf_err_png,
                            mark_click=dispatching and not intercepted,
                            meta=meta,
                        )
                        return StornoResult(
                            status=StornoStatus.UNCERTAIN,
                            bookmaker=self._bookmaker,
                            ticket_id=clean_tid,
                            dry_run=False,
                            verified=False,
                            observed_at=self._now(now_ts),
                            storno_window_seconds=self.storno_window_seconds,
                            storno_selector=storno_sel,
                            storno_xy=storno_xy,
                            anomaly_code=AnomalyCode.UNCERTAIN,
                            reason=f"storno_confirm_exception_uncertain:{sanitize_text(str(exc))}",
                            session_health=health,
                            audit_step_seq=unc_seq,
                        )
                    self._driver.wait_ms(150)
                    after_conf_png = self._safe_screenshot()
                    self._record_audit(
                        audit=eff_audit,
                        leg=leg,
                        state="STORNO_CONFIRMED_CLICK",
                        action="storno_confirm",
                        selector=conf_sel,
                        element_text=conf_label,
                        click_xy=conf_xy,
                        ticket_id=clean_tid,
                        outcome="confirmed_click",
                        before_screenshot=before_conf_png,
                        after_screenshot=after_conf_png,
                        dom_snapshot=self._capture_dom_html(self._selectors.open_ticket_row),
                        mark_click=True,
                    )

            # 8. Poll passively for Proof #1 (ticket_id_cancelled_proof) OR explicit storno rejection.
            proof_deadline = time.monotonic() + max(0.2, float(confirm_timeout_s))
            cancelled_proof: Optional[TicketIdCancelledProof] = None
            storno_rejection: Optional[tuple[str, str]] = None
            incomplete_receipt = False

            def read_receipt():
                nonlocal observed_rejection
                if refreshes:
                    check_session()
                error = rejection(proof_deadline)
                if observed_rejection and error != observed_rejection:
                    raise StornoConfirmationError("refund_conflict")
                observed_rejection = error
                proof = read_ticket(proof_deadline)
                if error and proof is not None:
                    raise StornoConfirmationError("refund_conflict")
                if proof is not None:
                    clear_view(proof_deadline)
                return proof, error

            while time.monotonic() < proof_deadline:
                try:
                    cancelled_proof, storno_rejection = observe(proof_deadline, read_receipt)
                except _IncompleteCancellation:
                    # Preserve post-press health and balance diagnostics, but
                    # never resume polling, navigate or release either proof.
                    incomplete_receipt = True
                    break
                if storno_rejection is not None or cancelled_proof is not None:
                    break
                self._driver.wait_ms(int(self._poll_interval_s * 1000))
            else:
                if refreshes:
                    raise BrowserDriverError("storno_observation_unresolved")

            if storno_rejection is not None and cancelled_proof is None:
                rej_sel, rej_text = storno_rejection
                after_rej_png = self._safe_screenshot()
                rej_dom = self._capture_dom_html((*self._selectors.storno_error_banner, *self._selectors.open_ticket_row))
                rej_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="STORNO_FAILED",
                    action="error",
                    selector=rej_sel,
                    element_text=rej_text,
                    ticket_id=clean_tid,
                    outcome="storno_rejected",
                    error_code=AnomalyCode.STORNO_FAILED.value,
                    error=rej_text,
                    after_screenshot=after_rej_png,
                    dom_snapshot=rej_dom,
                )
                return StornoResult(
                    status=StornoStatus.STORNO_FAILED,
                    bookmaker=self._bookmaker,
                    ticket_id=clean_tid,
                    dry_run=False,
                    verified=False,
                    observed_at=self._now(now_ts),
                    storno_window_seconds=self.storno_window_seconds,
                    storno_selector=storno_sel,
                    storno_xy=storno_xy,
                    anomaly_code=AnomalyCode.STORNO_FAILED,
                    reason=f"storno_rejected:{rej_text}",
                    session_health=health,
                    audit_step_seq=rej_seq,
                )

            # Snapshot post-storno header balance on tickets page BEFORE navigating to ledger (diagnostic ONLY).
            post_tickets_health = self.check_session_health(
                observed_at=self._now(now_ts),
                record_audit=False,
                state="STORNO_POST_TICKETS",
                audit=eff_audit,
                leg=leg,
            )

            # 9. Verify Proof #2 (ledger_credit_proof): check current page first, then navigate to ledger if needed!
            ledger_read = False
            empty = False
            ledger_deadline = proof_deadline
            ledger_start = refreshes

            def read_ledger():
                if refreshes > ledger_start:
                    check_session()
                    if rejection(ledger_deadline) or cancelled_proof is None:
                        raise StornoConfirmationError("refund_conflict")
                    # Before navigation the receipt is part of the same view.
                    # After navigation never go back to reconstruct a proof.
                    if not ledger_read and read_ticket(proof_deadline) != cancelled_proof:
                        raise StornoConfirmationError("refund_conflict")
                    check_observation_budget(ledger_deadline)
                if cancelled_proof is not None:
                    clear_view(ledger_deadline)
                credit = self._read_ledger_credit_proof(clean_tid, observed_at=self._now(observation_override))
                empty = ledger_read and credit is None and self._complete_empty_ledger(clean_tid)
                if cancelled_proof is not None:
                    clear_view(ledger_deadline)
                return credit, empty

            if cancelled_proof is None:
                # Preserve diagnostics only. A missing or malformed receipt
                # cannot be repaired by refreshing the ledger.
                ledger_proof, _ = read_ledger()
            else:
                ledger_proof, _ = observe(ledger_deadline, read_ledger)
            if not incomplete_receipt and ledger_proof is None and self._navigate_to_ledger_view(ledger_url):
                ledger_health = self.check_session_health(
                    observed_at=self._now(now_ts),
                    record_audit=False,
                    state="STORNO_LEDGER",
                    audit=eff_audit,
                    leg=leg,
                )
                if ledger_health.healthy:
                    ledger_read = True
                    ledger_start = refreshes
                    ledger_deadline = time.monotonic() + min(3.0, max(0.3, float(confirm_timeout_s) / 3.0))
                    while time.monotonic() < ledger_deadline:
                        ledger_proof, empty = observe(ledger_deadline, read_ledger)
                        if ledger_proof is not None or empty:
                            break
                        # Do not start another poll if its wait alone would
                        # exhaust the original budget. Keep diagnostics only.
                        if pilot and time.monotonic() + self._poll_interval_s >= ledger_deadline:
                            break
                        self._driver.wait_ms(int(self._poll_interval_s * 1000))

            # Check post-storno balance ONLY for diagnostic balance-delta detection (NEVER as refund proof!).
            post_health = self.check_session_health(
                observed_at=self._now(now_ts),
                record_audit=False,
                state="STORNO_VERIFY",
                audit=eff_audit,
                leg=leg,
            )
            eff_post_balance = (
                post_health.balance_minor
                if post_health.balance_minor is not None
                else post_tickets_health.balance_minor
            )
            balance_delta_cents = self._extract_balance_delta_cents(pre_balance_minor, eff_post_balance)
            verify_ts = self._now(observation_override)
            verify_png = self._safe_screenshot()
            verify_dom = self._capture_dom_html((*self._selectors.ledger_credit_row, *self._selectors.open_ticket_row))

            # 10. Strict Dual-Proof Validation (NEVER accept balance delta alone, NEVER copy ledger_proof.refunded_cents!).
            obs = DualProofRefundObservation(
                ticket_id=clean_tid,
                bookmaker=self._bookmaker,
                ticket_id_cancelled_proof=cancelled_proof,
                ledger_credit_proof=ledger_proof,
                balance_delta_cents=balance_delta_cents,
                observed_at=verify_ts,
            )
            effective_expected_cents = (
                exp_refund_cents if (exp_refund_cents is not None and exp_refund_cents > 0) else 0
            )
            effective_accepted_at = eff_accepted_at_arg if eff_accepted_at_arg is not None else 0.0

            try:
                if uses_pilot_refund_contract(self._bookmaker):
                    if not post_health.healthy or not post_tickets_health.healthy:
                        raise StornoConfirmationError("refund_unbound")
                    if incomplete_receipt and balance_delta_cents is None:
                        raise StornoConfirmationError("refund_unbound")
                    if row_stake_cents is not None and row_stake_cents != exp_refund_cents:
                        raise StornoConfirmationError("refund_conflict")
                    # Absence is safe to poll only after a complete, healthy read.
                    if (cancelled_proof is not None and ledger_proof is None and ledger_read and empty
                            and effective_expected_cents > 0 and self._complete_empty_ledger(clean_tid)):
                        cp = cancelled_proof.to_cancellation_proof()
                        validate_refund_finality(
                            cp, None, ticket_id=clean_tid, bookmaker=self._bookmaker, accepted_at=effective_accepted_at,
                            observed_at=verify_ts, received_at=self._now(observation_override),
                        )
                        pending_seq = self._record_audit(
                            audit=eff_audit, leg=leg, state="STORNO_UNVERIFIED", action="storno_confirm",
                            codes_only=True, outcome="awaiting_ledger_refund", meta={"dual_proof_confirmed": False},
                        )
                        clear_view(ledger_deadline)
                        return StornoResult(
                            status=StornoStatus.CANCELLED, bookmaker=self._bookmaker, ticket_id=clean_tid,
                            dry_run=False, verified=False, observed_at=verify_ts,
                            ticket_id_cancelled_proof=cancelled_proof, session_health=post_health,
                            dual_proof=DualProofCancellationEvidence(cancellation_proof=cp),
                            reason="awaiting_ledger_refund", audit_step_seq=pending_seq,
                        )
                if effective_expected_cents <= 0:
                    if balance_delta_cents is not None and (cancelled_proof is None or ledger_proof is None):
                        raise BalanceDeltaInsufficientError(
                            "Balance delta alone cannot confirm storno refund; explicit dual-proof & expected refund amount are required"
                        )
                    raise StornoConfirmationError(
                        "Missing positive expected_refund_cents/expected_stake_cents and ticket row stake; "
                        "refusing to self-validate ledger refund amount"
                    )
                validated_evidence = obs.validate_or_raise(
                    expected_stake_cents=effective_expected_cents,
                    accepted_at=effective_accepted_at,
                )
                clear_view(ledger_deadline)
            except BalanceDeltaInsufficientError as exc:
                pilot = uses_pilot_refund_contract(self._bookmaker)
                unv_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="STORNO_UNVERIFIED",
                    action="storno_confirm",
                    ticket_id=clean_tid,
                    outcome="storno_unverified_balance_delta_only",
                    error_code=AnomalyCode.STORNO_UNVERIFIED.value,
                    error="refund_unbound" if pilot else str(exc),
                    codes_only=pilot,
                    after_screenshot=verify_png,
                    dom_snapshot=verify_dom,
                    meta={
                        "dual_proof_confirmed": False,
                        "has_cancelled_proof": cancelled_proof is not None,
                        "has_ledger_proof": ledger_proof is not None,
                        "balance_delta_only": True,
                    },
                )
                return StornoResult(
                    status=StornoStatus.STORNO_UNVERIFIED,
                    bookmaker=self._bookmaker,
                    ticket_id=clean_tid,
                    dry_run=False,
                    verified=False,
                    observed_at=verify_ts,
                    storno_window_seconds=self.storno_window_seconds,
                    ticket_id_cancelled_proof=None,
                    ledger_credit_proof=None,
                    dual_proof=None,
                    balance_delta_only=True,
                    balance_delta_cents=balance_delta_cents,
                    storno_selector=storno_sel,
                    storno_xy=storno_xy,
                    anomaly_code=AnomalyCode.STORNO_UNVERIFIED,
                    reason="refund_unbound" if pilot else f"balance_delta_insufficient:{exc}",
                    session_health=post_health,
                    audit_step_seq=unv_seq,
                )
            except (StornoConfirmationError, ExecutionError, ValueError, TypeError) as exc:
                if uses_pilot_refund_contract(self._bookmaker):
                    raise StornoConfirmationError(refund_error_code(exc)) from None
                unv_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="STORNO_UNVERIFIED",
                    action="storno_confirm",
                    ticket_id=clean_tid,
                    outcome="storno_unverified",
                    error_code=AnomalyCode.STORNO_UNVERIFIED.value,
                    error=str(exc),
                    after_screenshot=verify_png,
                    dom_snapshot=verify_dom,
                    meta={
                        "dual_proof_confirmed": False,
                        "has_cancelled_proof": cancelled_proof is not None,
                        "has_ledger_proof": ledger_proof is not None,
                        "balance_delta_cents": balance_delta_cents,
                    },
                )
                return StornoResult(
                    status=StornoStatus.STORNO_UNVERIFIED,
                    bookmaker=self._bookmaker,
                    ticket_id=clean_tid,
                    dry_run=False,
                    verified=False,
                    observed_at=verify_ts,
                    storno_window_seconds=self.storno_window_seconds,
                    ticket_id_cancelled_proof=None,
                    ledger_credit_proof=None,
                    dual_proof=None,
                    balance_delta_only=bool(
                        balance_delta_cents is not None and (cancelled_proof is None or ledger_proof is None)
                    ),
                    balance_delta_cents=balance_delta_cents,
                    storno_selector=storno_sel,
                    storno_xy=storno_xy,
                    anomaly_code=AnomalyCode.STORNO_UNVERIFIED,
                    reason=f"dual_proof_incomplete:{exc}",
                    session_health=post_health,
                    audit_step_seq=unv_seq,
                )

            # BOTH independent proofs passed strict validation!
            conf_seq = self._record_audit(
                audit=eff_audit,
                leg=leg,
                state="STORNO_CONFIRMED",
                action="storno_confirm",
                ticket_id=clean_tid,
                outcome="storno_confirmed",
                after_screenshot=verify_png,
                dom_snapshot=verify_dom,
                meta={
                    "dual_proof_confirmed": True,
                    "cancellation_ref": cancelled_proof.cancellation_ref if cancelled_proof else None,
                    "ledger_entry_id": ledger_proof.ledger_entry_id if ledger_proof else None,
                    "refunded_cents": ledger_proof.refunded_cents if ledger_proof else None,
                },
            )
            clear_view(ledger_deadline)
            return StornoResult(
                status=StornoStatus.STORNO_CONFIRMED,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=False,
                verified=True,
                observed_at=verify_ts,
                storno_window_seconds=self.storno_window_seconds,
                ticket_id_cancelled_proof=cancelled_proof,
                ledger_credit_proof=ledger_proof,
                dual_proof=validated_evidence,
                balance_delta_only=False,
                balance_delta_cents=balance_delta_cents,
                storno_selector=storno_sel,
                storno_xy=storno_xy,
                anomaly_code=AnomalyCode.NONE,
                reason="dual_proof_confirmed",
                session_health=post_health,
                audit_step_seq=conf_seq,
            )
        except StornoConfirmationError as exc:
            reason = refund_error_code(exc)
            try:
                seq = self._record_audit(
                    audit=eff_audit, leg=leg, state="STORNO_UNVERIFIED", action="storno_confirm",
                    outcome="storno_unverified", error_code=AnomalyCode.STORNO_UNVERIFIED.value,
                    error=reason, meta={"zero_retry": True, "dual_proof_confirmed": False}, codes_only=True,
                )
            except Exception:
                seq = None
            return StornoResult(
                status=StornoStatus.STORNO_UNVERIFIED, bookmaker=self._bookmaker, ticket_id=clean_tid,
                dry_run=False, verified=False, observed_at=self._now(observation_override),
                anomaly_code=AnomalyCode.STORNO_UNVERIFIED, reason=reason, audit_step_seq=seq,
                storno_window_seconds=self.storno_window_seconds, storno_selector=storno_sel,
                storno_xy=storno_xy, session_health=health,
            )
        except Exception as exc:
            pilot = uses_pilot_refund_contract(self._bookmaker)
            reason = "refund_unbound" if pilot else f"post_storno_poll_exception:{sanitize_text(str(exc))}"
            if isinstance(exc, _StornoWindowExpired):
                reason = "storno_window_expired"
            after_exc_png = None if pilot else self._safe_screenshot()
            exc_dom = None if pilot else self._capture_dom_html((*self._selectors.open_ticket_row, *self._selectors.ledger_credit_row))
            unc_seq = None
            try:
                unc_seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="STORNO_UNCERTAIN",
                    action="storno_confirm",
                    selector=storno_sel,
                    element_text=storno_label,
                    click_xy=storno_xy,
                    ticket_id=clean_tid,
                    outcome="uncertain",
                    error_code=AnomalyCode.UNCERTAIN.value,
                    error=reason,
                    codes_only=pilot,
                    before_screenshot=before_storno_png,
                    after_screenshot=after_exc_png,
                    dom_snapshot=exc_dom,
                    mark_click=True,
                    meta={"zero_retry": True, "dual_proof_confirmed": False},
                )
            except Exception:
                unc_seq = None
            return StornoResult(
                status=StornoStatus.UNCERTAIN,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                dry_run=False,
                verified=False,
                observed_at=self._now(now_ts),
                storno_window_seconds=self.storno_window_seconds,
                storno_selector=storno_sel,
                storno_xy=storno_xy,
                anomaly_code=AnomalyCode.UNCERTAIN,
                reason=reason,
                session_health=health,
                audit_step_seq=unc_seq,
            )

    # ------------------------------------------------------------------
    # 5. query_ticket_status() — strictly read-only reconciliation & delayed dual-proof
    # ------------------------------------------------------------------

    def _complete_empty_ledger(self, ticket_id: str) -> bool:
        return complete_empty_ledger(self._driver, self._selectors, self._bookmaker, ticket_id)

    def _read_accepted_ticket_history_receipts(self, reread_request: Any) -> object:
        """Read-only hook for unfiltered history provider_receipt/v1 rows. Empty until verified."""
        del reread_request
        return ()

    def reread_accepted_ticket(
        self,
        reread_request: Any,
        *,
        audit: Any = None,
        now_ts: Optional[float] = None,
    ) -> Any:
        """Strictly read-only post-accept history re-read. Never submits, cancels, or navigates."""
        from ..pilot_contracts import PilotSubmitRequest, PilotTicketStatusResult
        from ..readers.accepted_ticket_reread import (
            AcceptedTicketRereadRequest,
            AcceptedTicketRereadResult,
            RereadStatus,
            verify_accepted_ticket_reread,
            verify_ticket_status_reread,
        )
        from .provider_receipts import ReceiptError, _validate_original_acceptance

        eff_audit = self._resolve_audit(audit)
        leg_num: Optional[int] = None
        leg_label: Optional[str] = None
        if (
            type(reread_request) is AcceptedTicketRereadRequest
            and type(reread_request.request) is PilotSubmitRequest
        ):
            leg_label = reread_request.request.leg_role.value
            leg_num = 1 if leg_label == "LEG1" else (2 if leg_label == "LEG2" else None)

        def halt(code: str) -> AcceptedTicketRereadResult:
            self._record_audit(
                audit=eff_audit,
                leg=leg_label,
                state="REREAD_ACCEPTED",
                action="read_receipt",
                outcome="uncertain",
                error_code=code,
                error=code,
                codes_only=True,
                meta={"halt_required": True, "second_submit_attempted": False},
            )
            return AcceptedTicketRereadResult(
                status=RereadStatus.UNCERTAIN_HALT,
                halt_required=True,
                reason_code=code,
                bookmaker=self._bookmaker,
                leg=leg_num,
            )

        if self.receipt_binding_verified is not True or self.history_reread_verified is not True:
            return halt("history_reread_unverified")
        if type(reread_request) is not AcceptedTicketRereadRequest:
            return halt("schema_invalid")
        if (
            type(reread_request.request) is not PilotSubmitRequest
            or reread_request.request.bookmaker != self._bookmaker
        ):
            return halt("receipt_unbound")
        try:
            _validate_original_acceptance(
                request=reread_request.request,
                accepted_result=reread_request.accepted_result,
                press_times=reread_request.press_times,
                original_received_at=reread_request.original_received_at,
                queried_at=reread_request.queried_at,
                original_receipt=reread_request.original_receipt,
                press_deadline=reread_request.press_deadline,
                deadline_at=reread_request.deadline_at,
            )
        except ReceiptError as exc:
            return halt(exc.reason_code)
        except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
            return halt("schema_invalid")

        health = self.check_session_health(
            observed_at=self._now(now_ts),
            record_audit=True,
            state="REREAD_ACCEPTED",
            audit=eff_audit,
            leg=leg_label,
        )
        if not health.healthy:
            return halt("history_read_failed")

        try:
            raw = self._read_accepted_ticket_history_receipts(reread_request)
            received_at = self._now(now_ts)
        except Exception:
            return halt("history_read_failed")

        if type(raw) in (TicketQueryResult, PilotTicketStatusResult, TicketStatusResult):
            res = verify_ticket_status_reread(
                reread_request,
                status_result=raw,
                received_at=received_at,
            )
        else:
            res = verify_accepted_ticket_reread(
                reread_request,
                history_receipts=raw,
                received_at=received_at,
            )
        self._record_audit(
            audit=eff_audit,
            leg=leg_label,
            state="REREAD_ACCEPTED",
            action="read_receipt",
            outcome="confirmed" if res.confirmed else "uncertain",
            error_code=None if res.confirmed else res.reason_code,
            error=None if res.confirmed else res.reason_code,
            codes_only=True,
            meta={"halt_required": res.halt_required, "second_submit_attempted": False},
        )
        return res

    def query_ticket_status(
        self,
        ticket_id: str | TicketStatusRequest,
        *,
        accepted_at: Optional[float] = None,
        placed_at: Optional[float] = None,
        expected_refund_cents: Optional[int] = None,
        expected_stake_cents: Optional[int] = None,
        expected_stake_eur: Optional[int] = None,
        tickets_url: Optional[str] = None,
        ledger_url: Optional[str] = None,
        navigate: bool = True,
        audit: Any = None,
        leg: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> TicketQueryResult:
        """Read-only reconciliation query for ``ticket_id`` or ``TicketStatusRequest`` (including delayed dual-proof)."""
        _check_refund_times(self._bookmaker, accepted_at, placed_at)
        raw_ticket_id: Any = ticket_id
        from_request_obj = False
        if not isinstance(ticket_id, str) and hasattr(ticket_id, "ticket_id"):
            from_request_obj = True
            req_bm = getattr(ticket_id, "bookmaker", None)
            if req_bm is not None and canonical_bookmaker(str(req_bm)) != self._bookmaker:
                raise ValueError(
                    f"TicketStatusRequest.bookmaker={req_bm!r} != adapter bookmaker={self._bookmaker!r}"
                )
            raw_ticket_id = getattr(ticket_id, "ticket_id", None)
            req_exp_stake = getattr(ticket_id, "expected_stake_cents", None)
            supplied = _resolve_expected_refund_cents(
                expected_stake_cents=expected_stake_cents, expected_refund_cents=expected_refund_cents,
                expected_stake_eur=expected_stake_eur)
            if supplied is not None and supplied != req_exp_stake:
                raise ValueError("refund_alias_mismatch")
            expected_refund_cents = expected_stake_cents = req_exp_stake
            prior = getattr(ticket_id, "accepted_at", None)
            if prior is not None:
                _check_refund_times(self._bookmaker, prior)
                if accepted_at is not None and accepted_at != prior:
                    raise ValueError("refund_time_invalid")
                accepted_at = prior
            if now_ts is None and not uses_pilot_refund_contract(self._bookmaker):
                req_ts = getattr(ticket_id, "queried_at", None)
                if req_ts is not None:
                    now_ts = float(req_ts)
            if leg is None:
                req_leg = getattr(ticket_id, "leg_role", None)
                if req_leg is not None:
                    leg = req_leg.value if isinstance(req_leg, Enum) else str(req_leg)
            req_meta = getattr(ticket_id, "metadata", None)
            if isinstance(req_meta, Mapping):
                if tickets_url is None and req_meta.get("tickets_url"):
                    tickets_url = str(req_meta["tickets_url"])
                if ledger_url is None and req_meta.get("ledger_url"):
                    ledger_url = str(req_meta["ledger_url"])
                if (not uses_pilot_refund_contract(self._bookmaker) and accepted_at is None
                        and placed_at is None and req_meta.get("accepted_at") is not None):
                    accepted_at = float(req_meta["accepted_at"])
                if "navigate" in req_meta and navigate is True:
                    navigate = bool(req_meta["navigate"])

        if accepted_at is not None and placed_at is not None and float(accepted_at) != float(placed_at):
            raise ValueError("accepted_at and placed_at disagree")
        eff_accepted_at_arg: Optional[float] = (
            float(accepted_at) if accepted_at is not None else (float(placed_at) if placed_at is not None else None)
        )

        now = self._now(now_ts)
        eff_audit = self._resolve_audit(audit)
        clean_tid = _refund_ticket_id(raw_ticket_id, self._bookmaker)
        if not clean_tid:
            if from_request_obj:
                return TicketQueryResult(
                    status=TicketStatus.UNKNOWN,
                    bookmaker=self._bookmaker,
                    ticket_id="",
                    observed_at=now,
                    anomaly_code=AnomalyCode.UNCERTAIN,
                    reason="ticket_id_missing",
                )
            raise ValueError("ticket_id must be a non-empty string")

        exp_refund_cents = _resolve_expected_refund_cents(
            expected_refund_cents=expected_refund_cents,
            expected_stake_cents=expected_stake_cents,
            expected_stake_eur=expected_stake_eur,
        )

        pilot = uses_pilot_refund_contract(self._bookmaker)

        def clear_view():
            if pilot:
                require_clear_refund_view(self._driver, self._selectors)

        def conflict():
            seq = self._record_audit(
                audit=eff_audit, leg=leg, state="QUERY_TICKET", action="read_receipt",
                outcome="unknown", error_code=AnomalyCode.UNCERTAIN.value, error="refund_conflict",
                codes_only=True, meta={"dual_proof_confirmed": False},
            )
            return TicketQueryResult(
                status=TicketStatus.UNKNOWN, bookmaker=self._bookmaker, ticket_id=clean_tid,
                observed_at=self._now(now_ts), anomaly_code=AnomalyCode.UNCERTAIN,
                reason="refund_conflict", audit_step_seq=seq,
            )

        nav_resp: Optional[NavigationResponse] = None
        if navigate:
            # A fresh page cannot repair a conflict on the view we just left.
            try:
                clear_view()
            except StornoConfirmationError:
                return conflict()
            nav_resp, nav_err = self._navigate_to_tickets_view(tickets_url)
            if pilot and nav_err == "refund_conflict":
                return conflict()
            if nav_err is not None:
                seq = self._record_audit(
                    audit=eff_audit,
                    leg=leg,
                    state="QUERY_TICKET",
                    action="open_tickets",
                    ticket_id=clean_tid,
                    outcome="navigation_error",
                    error_code=AnomalyCode.PROXY_ERROR.value,
                    error=nav_err,
                    after_screenshot=self._safe_screenshot(),
                )
                return TicketQueryResult(
                    status=TicketStatus.UNKNOWN,
                    bookmaker=self._bookmaker,
                    ticket_id=clean_tid,
                    observed_at=self._now(now_ts),
                    anomaly_code=AnomalyCode.PROXY_ERROR,
                    reason=nav_err,
                    audit_step_seq=seq,
                )

        health = self.check_session_health(
            response_meta=nav_resp.to_response_meta() if nav_resp is not None else None,
            observed_at=self._now(now_ts),
            record_audit=True,
            state="QUERY_TICKET",
            audit=eff_audit,
            leg=leg,
        )
        if not health.healthy:
            return TicketQueryResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self._bookmaker,
                ticket_id=clean_tid,
                observed_at=self._now(now_ts),
                anomaly_code=health.anomaly_code,
                reason=f"session_unhealthy:{health.status.value}:{health.detail}",
                session_health=health,
                audit_step_seq=health.audit_step_seq,
            )

        try:
            clear_view()
        except StornoConfirmationError:
            return conflict()
        _row_sel, rows = self._find_exact_ticket_rows(clean_tid)
        failure = "refund_conflict" if pilot and (_row_sel is None or len(rows) > 1) else None
        row_status = TicketReadStatus.UNKNOWN
        row_stake_cents: Optional[int] = None
        row_odds: Optional[Decimal] = None
        cancelled_proof = None
        try:
            if len(rows) == 1:
                row = rows[0]
                attr = refund_attributes(row) if pilot else row.get_attribute
                visible_status = refund_field(row, TICKET_STATUS_SUBSELECTORS) if pilot else None
                raw_status = (attr("data-ticket-status") or attr("data-status")
                              or (visible_status if pilot else _first_element_text(row, TICKET_STATUS_SUBSELECTORS)) or "")
                row_status = parse_ticket_status(raw_status)
                row_stake_cents = _parse_int_attr(attr("data-stake-cents"))
                if row_stake_cents is None:
                    raw_st = attr("data-stake") or _first_element_text(row, TICKET_STAKE_SUBSELECTORS)
                    row_stake_cents = parse_eur_cents(raw_st)
                raw_o = attr("data-odds") or _first_element_text(row, TICKET_ODDS_SUBSELECTORS)
                row_odds = parse_odds_decimal(raw_o) if raw_o else None
                if pilot and row_status == TicketReadStatus.CANCELLED:
                    cancelled_proof = self._pilot_cancelled_proof(row, attr, clean_tid, self._now(now_ts), visible_status)
            if not pilot:
                cancelled_proof = self._extract_ticket_id_cancelled_proof(clean_tid, observed_at=self._now(now_ts))
            clear_view()
            ledger_proof = self._read_ledger_credit_proof(clean_tid, observed_at=self._now(now_ts))
            clear_view()
            if cancelled_proof is not None and ledger_proof is None and navigate:
                if self._navigate_to_ledger_view(ledger_url):
                    if not self.check_session_health(observed_at=self._now(now_ts), record_audit=False).healthy:
                        raise StornoConfirmationError("refund_unbound")
                    clear_view()
                    ledger_proof = self._read_ledger_credit_proof(clean_tid, observed_at=self._now(now_ts))
                    clear_view()
        except Exception as exc:
            if not pilot and not isinstance(exc, StornoConfirmationError):
                raise
            failure = refund_error_code(exc)
            ledger_proof = None

        # A malformed cancellation row must not become a ledger-only answer
        # that could silently attach to a previously persisted receipt.
        if pilot and (failure or cancelled_proof is None or exp_refund_cents is None
                      or row_stake_cents is not None and row_stake_cents != exp_refund_cents):
            if row_status == TicketReadStatus.CANCELLED and not failure:
                failure = "refund_unbound" if cancelled_proof is None or exp_refund_cents is None else "refund_conflict"
            cancelled_proof = ledger_proof = None

        balance_delta_cents = self._extract_balance_delta_cents(None, None)
        obs = DualProofRefundObservation(
            ticket_id=clean_tid,
            bookmaker=self._bookmaker,
            ticket_id_cancelled_proof=cancelled_proof,
            ledger_credit_proof=ledger_proof,
            balance_delta_cents=balance_delta_cents,
            observed_at=self._now(now_ts),
        )
        eff_expected = (
            exp_refund_cents
            if (exp_refund_cents is not None and exp_refund_cents > 0)
            else (row_stake_cents if (row_stake_cents is not None and row_stake_cents > 0) else 0)
        )
        dual_confirmed = False
        validated_ev: Optional[DualProofCancellationEvidence] = None
        if cancelled_proof is not None or ledger_proof is not None or balance_delta_cents is not None:
            try:
                validated_ev = obs.to_evidence()
                if eff_expected > 0 and ledger_proof and cancelled_proof:
                    validated_ev = obs.validate_or_raise(
                        expected_stake_cents=eff_expected,
                        accepted_at=eff_accepted_at_arg if eff_accepted_at_arg is not None else 0.0,
                    )
                    dual_confirmed = True
                elif pilot:
                    # The parser can inspect a partial record without a fill.
                    # This boundary may release a reusable receipt only for a
                    # known acceptance and a positively complete empty ledger.
                    if cancelled_proof is None or eff_accepted_at_arg is None:
                        raise StornoConfirmationError("refund_unbound")
                    validate_refund_finality(
                        validated_ev.cancellation_proof, None, ticket_id=clean_tid, bookmaker=self._bookmaker,
                        accepted_at=eff_accepted_at_arg, observed_at=obs.observed_at, received_at=self._now(now_ts),
                        expected_refund_cents=eff_expected,
                    )
                    if not self._complete_empty_ledger(clean_tid):
                        raise StornoConfirmationError("refund_unbound")
                clear_view()
            except Exception as exc:
                if not pilot and not isinstance(exc, (ExecutionError, ValueError, TypeError)):
                    raise
                if pilot:
                    failure = refund_error_code(exc)
                validated_ev = cancelled_proof = ledger_proof = None
                dual_confirmed = False

        if row_status == TicketReadStatus.CANCELLED:
            t_status = TicketStatus.CANCELLED
            anomaly = AnomalyCode.NONE if dual_confirmed or (pilot and validated_ev) else AnomalyCode.STORNO_UNVERIFIED
            reason = "cancelled_dual_proof_confirmed" if dual_confirmed else "cancelled_pending_dual_proof"
        elif row_status == TicketReadStatus.REJECTED:
            t_status = TicketStatus.REJECTED
            anomaly = AnomalyCode.NONE
            reason = "ticket_rejected"
        elif row_status in (TicketReadStatus.ACCEPTED, TicketReadStatus.SETTLED):
            t_status = TicketStatus.CONFIRMED
            anomaly = AnomalyCode.NONE
            reason = f"ticket_{row_status.value}"
        elif row_status == TicketReadStatus.OPEN:
            t_status = TicketStatus.PENDING
            anomaly = AnomalyCode.NONE
            reason = "ticket_open"
        else:
            t_status = TicketStatus.UNKNOWN
            anomaly = AnomalyCode.UNCERTAIN if len(rows) != 1 else AnomalyCode.NONE
            reason = "ticket_not_found" if len(rows) == 0 else (f"ticket_ambiguous:{len(rows)}" if len(rows) > 1 else "ticket_status_unknown")

        if failure:
            reason = failure
            if t_status != TicketStatus.CANCELLED:
                t_status, anomaly = TicketStatus.UNKNOWN, AnomalyCode.UNCERTAIN
                row_stake_cents = row_odds = None

        screenshot = None if failure else self._safe_screenshot()
        dom = None if failure else self._capture_dom_html((*self._selectors.open_ticket_row, *self._selectors.ledger_credit_row))
        if validated_ev is not None:
            try:
                clear_view()
            except StornoConfirmationError:
                return conflict()
        q_seq = self._record_audit(
            audit=eff_audit,
            leg=leg,
            state="QUERY_TICKET",
            action="read_receipt",
            ticket_id=clean_tid,
            observed_odds=row_odds,
            stake_cents=row_stake_cents,
            outcome=t_status.value.lower(),
            error_code=None if anomaly == AnomalyCode.NONE else anomaly.value,
            error=failure,
            codes_only=bool(failure),
            after_screenshot=screenshot,
            dom_snapshot=dom,
            meta={"dual_proof_confirmed": dual_confirmed},
        )
        if validated_ev is not None:
            try:
                clear_view()
            except StornoConfirmationError:
                return conflict()
        return TicketQueryResult(
            status=t_status,
            bookmaker=self._bookmaker,
            ticket_id=clean_tid,
            observed_at=self._now(now_ts),
            accepted_stake_cents=row_stake_cents,
            accepted_odds=row_odds,
            # A prior fill bounds the refund. It is not a newly observed acceptance.
            accepted_at=None if pilot else eff_accepted_at_arg,
            ticket_id_cancelled_proof=cancelled_proof,
            ledger_credit_proof=ledger_proof,
            dual_proof=validated_ev,
            dual_proof_confirmed=dual_confirmed,
            balance_delta_only=bool(
                balance_delta_cents is not None and (cancelled_proof is None or ledger_proof is None)
            ),
            balance_delta_cents=balance_delta_cents,
            anomaly_code=anomaly,
            reason=reason,
            session_health=health,
            audit_step_seq=q_seq,
        )


# ---------------------------------------------------------------------------
# Bridge to ``surebet.execution.adapter.BookmakerExecutionAdapter`` Protocol
# ---------------------------------------------------------------------------


class CoreExecutionAdapterBridge:
    """Adapts a ``BaseBrowserExecutionAdapter`` to ``surebet.execution.adapter.BookmakerExecutionAdapter``.

    Allows ``AG-PILOT-CORE`` to drive ``FortunaSKAdapter`` / ``NikeSKAdapter`` using
    canonical ``PrepareLegRequest`` / ``SubmitLegRequest`` / ``CancelTicketRequest`` DTOs.
    """

    def __init__(
        self,
        adapter: BaseBrowserExecutionAdapter,
        *,
        dry_run: bool = True,
        pilot_guard: Optional[PilotArmGuard] = None,
        audit: Any = None,
    ) -> None:
        self._adapter = adapter
        self._dry_run = bool(dry_run)
        self._pilot_guard = pilot_guard
        self._audit = audit
        self._prepared_by_token: dict[str, PrepareLegResult] = {}

    @property
    def adapter_name(self) -> str:
        return f"browser:{self._adapter.bookmaker}"

    @property
    def execution_mode(self) -> ExecutionMode:
        return ExecutionMode.OFFLINE_DRY_RUN if self._dry_run else ExecutionMode.LIVE

    @property
    def is_offline_mock(self) -> bool:
        return False

    def prepare_leg(self, request: PrepareLegRequest) -> CorePrepareLegResult:
        if request.requested_stake_cents % 100 != 0:
            return CorePrepareLegResult(
                status=PrepareStatus.REJECTED,
                bookmaker=self._adapter.bookmaker,
                observed_at=request.requested_at,
                selection_open=False,
                reason="stake_must_be_whole_euros",
            )
        match_url = str(request.metadata.get("match_url") or "")
        market = str(request.metadata.get("market") or request.market_id)
        selection = str(request.metadata.get("selection") or request.outcome)
        min_odds = request.metadata.get("min_acceptable_odds", request.expected_odds)
        res = self._adapter.prepare_leg(
            match_url=match_url,
            market=market,
            selection=selection,
            stake_eur=request.requested_stake_cents // 100,
            min_acceptable_odds=min_odds,
            selection_id=request.selection_id or None,
            market_id=request.market_id or None,
            event_name=request.fixture or None,
            expected_odds=request.expected_odds,
            audit=self._audit,
            leg=request.leg_role.value,
            now_ts=request.requested_at,
        )
        if res.ready and res.prepare_token:
            self._prepared_by_token[res.prepare_token] = res
        return res.to_core_result()

    def submit_leg(self, request: SubmitLegRequest) -> CoreSubmitLegResult:
        prep = self._prepared_by_token.get(request.prepare_token or "")
        if prep is None:
            return CoreSubmitLegResult(
                status=SubmitStatus.REJECTED,
                bookmaker=self._adapter.bookmaker,
                observed_at=request.submitted_at,
                reason="missing_prepared_leg_for_token",
            )
        res = self._adapter.submit_leg(
            prep,
            dry_run=self._dry_run,
            pilot_guard=self._pilot_guard,
            audit=self._audit,
            leg=request.leg_role.value,
            now_ts=request.submitted_at,
        )
        return res.to_core_result()

    def query_ticket_status(self, request: TicketStatusRequest) -> TicketStatusResult:
        if request.bookmaker != self._adapter.bookmaker:
            raise ValueError("refund_unbound")
        if not request.ticket_id:
            return TicketStatusResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self._adapter.bookmaker,
                observed_at=request.queried_at,
                reason="ticket_id_missing",
            )
        res = self._adapter.query_ticket_status(
            request.ticket_id,
            expected_stake_cents=request.expected_stake_cents,
            accepted_at=request.accepted_at,
            navigate=bool(request.metadata.get("navigate", False)),
            audit=self._audit,
            leg=request.leg_role.value if request.leg_role is not None else None,
            now_ts=None if uses_pilot_refund_contract(request.bookmaker) else request.queried_at,
        )
        return res.to_core_result()

    def cancel_ticket(self, request: CancelTicketRequest) -> CancelTicketResult:
        res = self._adapter.cancel_leg_online(
            request,
            dry_run=self._dry_run,
            pilot_guard=self._pilot_guard,
            audit=self._audit,
        )
        return res.to_core_result()


assert isinstance(BookmakerExecutionAdapter, type)


__all__ = [
    "ActiveSelectorMap",
    "AdapterPrepareStatus",
    "AdapterSubmitStatus",
    "AnomalyCode",
    "BaseBrowserExecutionAdapter",
    "CoreExecutionAdapterBridge",
    "DEFAULT_PILOT_MAX_STAKE_EUR",
    "PHASE_B_LIVE_EXECUTION_ENV",
    "PilotArmGuard",
    "PilotLockError",
    "PrepareLegResult",
    "SELECTOR_STATUS_HYBRID_LIVE_R21",
    "SELECTOR_STATUS_PROVISIONAL",
    "SELECTOR_STATUS_VERIFIED_LIVE_R21",
    "SessionHealthResult",
    "SessionHealthStatus",
    "StornoResult",
    "StornoStatus",
    "SubmitLegResult",
    "TicketQueryResult",
]
