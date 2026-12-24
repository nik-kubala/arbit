"""Periodic serialized session keep-alive & 1-attempt autofill relogin coordinator (R22 Fix #2).

Runs inside the unprivileged ``surebet-server`` Inspector process and preserves strict
privilege isolation:
- NEVER touches ``/var/lib/surebet-phase-b/profiles/*``, ``Login Data``, ``Cookies``,
  or ``/etc/surebet-phase-b/proxy.json``.
- Communicates exclusively via ``session_bridge`` (``session-broker.sock``) with
  strictly allowlisted ``keepalive`` / ``relogin`` actions.
- NEVER holds SQLite locks across AF_UNIX socket or browser I/O.
- Serializes ``FortunaSK`` -> stagger (``>= 20s``) -> ``NikeSK``.
- Enforces strict anti-lockout circuit-breaker: max 1 autofill attempt per detected
  logout episode + durable ``>= 20 min`` cooldown persisted in ``pilot_state.sqlite3``
  + 0 retry loops + 1 clear Slovak Telegram alert + live pilot HALT if armed.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging
import math
import re
import threading
import time
from typing import Any

from .pilot_contracts import (
    AUTO_RELOGIN_BOOKMAKERS_SET,
    PILOT_BOOKMAKERS,
    PILOT_BOOKMAKERS_SET,
    PILOT_KEEPALIVE_STAGGER_SEC,
    PILOT_RELOGIN_COOLDOWN_SEC,
    SESSION_BOOKMAKERS,
    PilotSessionStatus,
    SessionHealthResult,
    parse_timestamp_float,
    sanitize_pilot_text,
    validate_auto_relogin_bookmaker,
    validate_pilot_bookmaker,
    validate_session_bookmaker,
)
from .pilot_exec_bridge import PilotDeferError
from .pilot_store import PilotStore

log = logging.getLogger("surebet.execution.pilot_session_keeper")

MIN_PERIODIC_STAGGER_SEC: float = 20.0

_HTTP_5XX_REASON_RE = re.compile(r"^http_5\d\d$")
_HTTP_5XX_DETAIL_RE = re.compile(r"\b(?:500|502|503|504)\b")
_TRANSIENT_GATE_KINDS: frozenset[str] = frozenset(
    {
        "main_document_load_failed",
        "http_5xx",
        "transport_error",
        "cdp_transport_broken",
        "probe_timeout",
    }
)
_PERMANENT_GATE_KINDS: frozenset[str] = frozenset(
    {
        "unexpected_html",
        "unexpected_origin",
        "captcha",
        "2fa",
        "challenge_2fa",
        "challenge_2fa_captcha",
        "cloudflare_waf",
        "http_401_unauthorized",
        "http_403_forbidden",
        "http_407_proxy_auth",
        "http_429_rate_limit",
        "maintenance",
        "geo_block",
        "session_logged_out",
        "login_required",
    }
)
# The check could not decide. That is neither a logout nor an access gate, so look again, read-only.
_INCONCLUSIVE_REASONS: frozenset[str] = frozenset(
    {
        "probe_inconclusive",
        "logged_in_indicator_missing",
        "ambiguous_header",
        "conflicting_session",
        "session_page_changed",
        "unexpected_frame_chain",
        "tipsport_error_page",
        "site_error_page",
    }
)
_NOT_SUBMITTED_PREFIX = "relogin_not_submitted:"
MAX_INCONCLUSIVE_CHECKS: int = 3
SITE_DOWN_RETRY_SEC: float = 300.0
MAX_SITE_DOWN_RETRIES: int = 12  # One hour, then the outage is reported instead of retried.
_LOGIN_STOPS: tuple[str, ...] = ("auto_relogin_outcome_unknown", "auto_relogin_daily_limit")
MAX_AUTO_LOGINS_PER_DAY: int = 12  # Submitted logins per bookmaker in 24 h, successful ones too.
MAX_PARKED_CHECKS: int = 6  # About two hours of 20 min cooldowns, then only the operator can wake it.
_STARTUP_RECONCILE_ALLOWED_REASONS: frozenset[str] = frozenset(
    {
        "active_browser_lock",
        "unexpected_html",
        "probe_failed",
        "main_document_load_failed",
        "http_5xx",
        "transport_error",
        "cdp_transport_broken",
        "probe_timeout",
    }
)
_STARTUP_RECONCILE_FORBIDDEN_REASONS: frozenset[str] = _PERMANENT_GATE_KINDS - frozenset({"unexpected_html"})
_FORK_BUSY_CODES: frozenset[str] = frozenset(
    {
        "fork_limit_busy",
        "broker_thread_exhausted",
    }
)
_PROBE_FAILED_TRANSIENT_TOKENS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "main_document_load_failed",
    "loading_failed",
    "connection reset",
    "connection refused",
    "connection aborted",
    "unreachable",
    "transport_error",
    "network error",
    "temporary failure",
    "http_5",
    "can't start new thread",
    "resource temporarily unavailable",
    "fork rejected",
    "fork_limit_busy",
    "broker_thread_exhausted",
)


def _strip_gate_prefix(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("access_gate_blocked:"):
        return text.split(":", 1)[1].strip()
    return text


def _parse_balance_minor(raw: Mapping[str, Any], now: float) -> int | None:
    # Never attach the fallback keepalive clock to a balance without its own observation.
    checked = parse_timestamp_float(raw.get("checked_at"))
    if raw.get("currency") != "EUR" or not checked or checked > now + 60.0:
        return None
    val = raw.get("balance_minor", raw.get("balance_cents"))
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


class PilotSessionKeeper:
    """Serialized keep-alive + safe 1-attempt autofill relogin coordinator for FortunaSK & NikeSK."""

    def __init__(
        self,
        store: PilotStore,
        session_bridge: Any,
        *,
        exec_client: Any = None,
        telegram_notifier: Any = None,
        session_lock: threading.Lock | None = None,
        stagger_sec: float = float(PILOT_KEEPALIVE_STAGGER_SEC),
        manual_stagger_sec: float = 2.0,
        relogin_cooldown_sec: int = PILOT_RELOGIN_COOLDOWN_SEC,
        poll_interval_sec: float = 30.0,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._store = store
        self._bridge = session_bridge
        self._exec_client = exec_client
        self._telegram = telegram_notifier
        self._session_lock = session_lock if session_lock is not None else threading.Lock()
        self._stagger_sec = max(MIN_PERIODIC_STAGGER_SEC, float(stagger_sec))
        self._manual_stagger_sec = max(0.0, float(manual_stagger_sec))
        self._relogin_cooldown_sec = max(PILOT_RELOGIN_COOLDOWN_SEC, int(relogin_cooldown_sec))
        self._poll_interval_sec = max(1.0, float(poll_interval_sec))
        self._clock = clock or time.time
        self._sleep_fn = sleep_fn
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._alert_lock = threading.Lock()
        self._alerted_episodes: set[str] = set()
        self._startup_reconciled_non_live: set[str] = set()
        self._parked_checks: dict[str, int] = {}
        self._site_down: dict[str, tuple[int, float]] = {}  # Logged-out book: (failures so far, next try at).
        self._inconclusive: dict[str, tuple[int, float]] = {}  # bookmaker -> (checks so far, next check at)
        self._last_cold_probe_at: dict[str, float] = {}  # bookmaker -> last via=session probe time

    @property
    def stagger_sec(self) -> float:
        return self._stagger_sec

    @property
    def relogin_cooldown_sec(self) -> int:
        return self._relogin_cooldown_sec

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="pilot-session-keeper",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop_event.set()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)
        self._thread = None

    def _wait_interruptible(self, seconds: float) -> bool:
        """Wait up to ``seconds``; return True if stopped early."""
        if seconds <= 0:
            return self._stop_event.is_set()
        if self._sleep_fn is not None:
            self._sleep_fn(float(seconds))
            return self._stop_event.is_set()
        return self._stop_event.wait(timeout=float(seconds))

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_cycle(force=False, acquire_lock=True)
            except Exception as exc:
                log.warning("PilotSessionKeeper tick error: %s", type(exc).__name__)
            if self._stop_event.wait(timeout=self._poll_interval_sec):
                return

    def clear_alerted(self, bookmaker: str) -> None:
        """Clear in-memory per-episode alert suppression (e.g. after manual VNC login verified)."""
        with self._alert_lock:
            self._alerted_episodes.discard(bookmaker)

    def _notify_vnc_once(
        self,
        bookmaker: str,
        reason: str,
        *,
        auto_relogin_attempted: bool,
        pilot_halted: bool,
        prev_manual_vnc: bool,
        prev_logged_in: bool = False,
    ) -> bool:
        """Send strictly 1 clear Slovak Telegram alert per logout/failure episode."""
        if prev_manual_vnc:
            return False
        with self._alert_lock:
            if prev_logged_in:
                self._alerted_episodes.discard(bookmaker)
            if bookmaker in self._alerted_episodes:
                return False
            self._alerted_episodes.add(bookmaker)

        tg = self._telegram
        if tg is None:
            return False
        fn = getattr(tg, "notify_session_vnc_required", None)
        if callable(fn):
            try:
                fn(
                    bookmaker=bookmaker,
                    reason=reason,
                    auto_relogin_attempted=auto_relogin_attempted,
                    pilot_halted=pilot_halted,
                    cooldown_minutes=int(math.ceil(self._relogin_cooldown_sec / 60.0)),
                )
                return True
            except Exception as exc:
                log.warning("PilotSessionKeeper telegram alert failed: %s", type(exc).__name__)
                return False
        fallback = getattr(tg, "notify_anomaly_stop", None)
        if callable(fallback):
            try:
                fallback(
                    anomaly_kind="LOGGED_OUT",
                    reason=f"Vyžaduje sa ručné VNC prihlásenie pre {bookmaker}: {reason}",
                    bookmaker=bookmaker,
                )
                return True
            except Exception:
                return False
        return False

    def _try_warm_exec_keepalive(self, bookmaker: str) -> dict[str, Any] | None:
        """If ``exec-broker`` holds a warm browser for ``bookmaker``, run keep-alive on it directly.

        Zero 2nd Chromium process, zero ``SingletonLock`` conflict, and ``exec-broker`` re-parks
        the warm tab on ``about:blank`` right after checking. Returns ``None`` to fall back to
        ``session-broker`` whenever the warm browser is ``off`` or ``exec-broker`` is unavailable.
        """
        ec = self._exec_client
        if ec is None:
            return None
        ws_fn = getattr(ec, "warm_status", None)
        chk_fn = getattr(ec, "check_session_health", None)
        if not callable(ws_fn) or not callable(chk_fn):
            return None
        try:
            ws = ws_fn(timeout_sec=2.0)
        except Exception:
            return None
        if not isinstance(ws, Mapping) or ws.get("ok") is not True:
            return None
        pool = ws.get("warm_pool")
        if not isinstance(pool, Mapping):
            return None
        browsers = pool.get("browsers")
        if not isinstance(browsers, Mapping):
            return None
        slot = browsers.get(bookmaker)
        if not isinstance(slot, Mapping):
            return None
        if slot.get("state") == "warming":
            return {
                "ok": True,
                "deferred": True,
                "defer_reason": "warm_slot_warming",
                "keepalive_status": "deferred_busy",
                "detail": "warm_slot_warming",
                "via_warm_pool": True,
            }
        if slot.get("state") not in ("ready", "busy") or slot.get("browser_mode") != "warm":
            return None

        try:
            resp = chk_fn(bookmaker)
        except Exception as exc:
            is_def, def_st, def_reason = self._classify_defer_exc(exc)
            if is_def:
                return {
                    "ok": True,
                    "deferred": True,
                    "defer_reason": def_reason,
                    "keepalive_status": def_st,
                    "detail": sanitize_pilot_text(def_reason)[:160],
                    "via_warm_pool": True,
                }
            return None

        if not isinstance(resp, Mapping):
            return None
        if resp.get("ok") is True and isinstance(resp.get("health"), Mapping):
            out = dict(resp["health"])
            out["via_warm_pool"] = True
            out["browser_mode"] = str(resp.get("browser_mode") or "warm")
            return out
        err = str(resp.get("error") or "").strip().lower()
        if err in ("single_flight_busy", "bookmaker_operation_busy", "cpu_psi_guard", "mem_guard"):
            return {
                "ok": True,
                "deferred": True,
                "defer_reason": err,
                "keepalive_status": "deferred_busy" if err in ("single_flight_busy", "bookmaker_operation_busy") else "deferred_cpu_psi",
                "detail": sanitize_pilot_text(str(resp.get("detail") or err))[:160],
                "via_warm_pool": True,
            }
        return None

    def _call_bridge_keepalive(self, bookmaker: str) -> dict[str, Any]:
        warm_res = self._try_warm_exec_keepalive(bookmaker)
        if warm_res is not None:
            return warm_res
        if bookmaker not in PILOT_BOOKMAKERS_SET:
            # Fall back to the bounded read-only probe, never the login form.
            res = self._bridge.check(bookmaker)
            if not isinstance(res, Mapping):
                raise RuntimeError("invalid_keepalive_response")
            return dict(res)
        fn = getattr(self._bridge, "keepalive", None)
        if callable(fn):
            res = fn(bookmaker)
        else:
            res = self._bridge.check(bookmaker)
        if not isinstance(res, Mapping):
            raise RuntimeError("invalid_keepalive_response")
        return dict(res)

    def _call_bridge_relogin(self, bookmaker: str) -> dict[str, Any]:
        bm = validate_auto_relogin_bookmaker(bookmaker)
        fn = getattr(self._bridge, "relogin", None)
        if not callable(fn):
            raise RuntimeError("relogin_unsupported")
        res = fn(bm)
        if not isinstance(res, Mapping):
            raise RuntimeError("invalid_relogin_response")
        return dict(res)

    @staticmethod
    def _is_deferred(raw: Mapping[str, Any]) -> tuple[bool, str, str]:
        gate_raw = raw.get("gate")
        gate_dict = gate_raw if isinstance(gate_raw, Mapping) else {}
        gate_tok = _strip_gate_prefix(gate_dict.get("kind") if gate_dict else (raw.get("gate_kind") or gate_raw))
        gate_reason_tok = str(raw.get("gate_reason") or gate_dict.get("reason") or "").strip().lower()
        att_tok = _strip_gate_prefix(raw.get("attention_reason"))
        reason_tok = _strip_gate_prefix(raw.get("reason"))
        defer_reason_tok = str(raw.get("defer_reason") or "").strip().lower()
        raw_status_low = str(raw.get("status") or "").strip().lower()
        raw_http_st = raw.get("http_status")
        is_http_4xx = isinstance(raw_http_st, int) and not isinstance(raw_http_st, bool) and 400 <= raw_http_st < 500
        has_perm_or_guest = bool(
            raw.get("guest_detected")
            or gate_tok in _PERMANENT_GATE_KINDS
            or att_tok in _PERMANENT_GATE_KINDS
            or reason_tok in _PERMANENT_GATE_KINDS
            or is_http_4xx
        )
        if raw.get("deferred") is True:
            defer_reason = str(raw.get("defer_reason") or raw.get("error") or "cpu_psi_high").strip().lower()
            if defer_reason in _FORK_BUSY_CODES and has_perm_or_guest:
                return False, "", ""
            ka_st = (
                "deferred_busy"
                if defer_reason in (
                    "lock_busy",
                    "single_flight_busy",
                    "bookmaker_operation_busy",
                    "active_browser_lock",
                    "warm_slot_warming",
                    "busy",
                    *_FORK_BUSY_CODES,
                    *_TRANSIENT_GATE_KINDS,
                )
                else "deferred_cpu_psi"
            )
            return True, ka_st, defer_reason
        ka_raw = str(raw.get("keepalive_status") or "").strip().lower()
        if ka_raw in ("deferred_cpu_psi", "deferred_busy"):
            defer_reason = str(raw.get("defer_reason") or raw.get("detail") or ka_raw).strip().lower()
            if defer_reason in _FORK_BUSY_CODES and has_perm_or_guest:
                return False, "", ""
            return True, ka_raw, defer_reason
        err_raw = str(raw.get("error") or "").strip().lower()
        if err_raw in ("host_headroom_pause", "cpu_psi_high", "cpu_psi_guard", "mem_low", "mem_guard"):
            return True, "deferred_cpu_psi", err_raw
        if err_raw in ("session_conflict", "profile_locked", "lock_busy", "single_flight_busy", "bookmaker_operation_busy", "active_browser_lock"):
            return True, "deferred_busy", err_raw
        if (
            att_tok == "active_browser_lock"
            and not raw.get("guest_detected")
            and not raw.get("gate_blocked")
            and raw.get("gate_kind") in (None, "", "none")
            and raw.get("gate") in (None, "", "none")
        ):
            return True, "deferred_busy", "active_browser_lock"
        # Retryable transport/load failures (never mask guests or permanent auth/WAF/HTML gates).
        if not raw.get("guest_detected"):
            if is_http_4xx:
                return False, "", ""
            is_5xx_legacy = gate_tok == "unexpected_html" and bool(_HTTP_5XX_REASON_RE.match(gate_reason_tok))
            is_load_legacy = gate_tok == "unexpected_html" and gate_reason_tok == "main_document_load_failed"
            if is_5xx_legacy:
                return True, "deferred_busy", "http_5xx"
            if is_load_legacy:
                return True, "deferred_busy", "main_document_load_failed"
            if gate_tok in _PERMANENT_GATE_KINDS or att_tok in _PERMANENT_GATE_KINDS or reason_tok in _PERMANENT_GATE_KINDS:
                return False, "", ""
            if any(_HTTP_5XX_REASON_RE.match(tok) for tok in (gate_reason_tok, att_tok, reason_tok)):
                return True, "deferred_busy", "http_5xx"
            for cand in (defer_reason_tok, err_raw, reason_tok, att_tok):
                if cand in _FORK_BUSY_CODES:
                    return True, "deferred_busy", cand
            for cand in (gate_tok, att_tok, err_raw, reason_tok):
                if cand in _TRANSIENT_GATE_KINDS:
                    return True, "deferred_busy", cand
            if "probe_failed" in (att_tok, err_raw, reason_tok):
                transient_flag = raw.get("transient") is True or gate_dict.get("transient") is True
                detail_low = f"{raw.get('detail') or ''} {raw.get('error') or ''}".strip().lower()
                detail_is_perm = any(
                    tok in detail_low
                    for tok in (
                        "401", "403", "404", "407", "429",
                        "captcha", "2fa", "waf", "geo_block", "maintenance",
                        "unexpected_origin", "unexpected_html",
                        "proxy config", "symlink", "permission",
                    )
                )
                if detail_is_perm:
                    return False, "", ""
                if transient_flag:
                    return True, "deferred_busy", "probe_failed"
                if "timed out" in detail_low or "timeout" in detail_low:
                    return True, "deferred_busy", "probe_timeout"
                if _HTTP_5XX_DETAIL_RE.search(detail_low) or "http_5" in detail_low:
                    return True, "deferred_busy", "http_5xx"
                if any(tok in detail_low for tok in _PROBE_FAILED_TRANSIENT_TOKENS):
                    return True, "deferred_busy", "probe_failed"
            if (
                raw_status_low != "logged_out"
                and (raw.get("transient") is True or gate_dict.get("transient") is True)
            ):
                if att_tok in _TRANSIENT_GATE_KINDS:
                    return True, "deferred_busy", att_tok
                if reason_tok in _TRANSIENT_GATE_KINDS:
                    return True, "deferred_busy", reason_tok
                if gate_reason_tok in _TRANSIENT_GATE_KINDS:
                    return True, "deferred_busy", gate_reason_tok
                if att_tok == "navigation_error" or reason_tok == "navigation_error":
                    return True, "deferred_busy", "transport_error"
                return True, "deferred_busy", (att_tok or reason_tok or gate_reason_tok or "transport_error")
        return False, "", ""

    @staticmethod
    def _classify_defer_exc(exc: Exception) -> tuple[bool, str, str]:
        code = str(getattr(exc, "code", "") or "").strip().lower()
        status = getattr(exc, "status", getattr(exc, "http_status", None))
        if code in ("host_headroom_pause", "cpu_psi_high", "cpu_psi_guard", "mem_low", "mem_guard"):
            return True, "deferred_cpu_psi", code
        if status == 409 or code in (
            "session_conflict",
            "profile_locked",
            "lock_busy",
            "single_flight_busy",
            "bookmaker_operation_busy",
            "active_browser_lock",
            *_FORK_BUSY_CODES,
            *_TRANSIENT_GATE_KINDS,
        ):
            return True, "deferred_busy", code or "lock_busy"
        return False, "", code or type(exc).__name__

    def _needs_startup_reconcile(self, sess: SessionHealthResult) -> bool:
        if (
            sess.bookmaker in PILOT_BOOKMAKERS_SET
            or sess.logged_in
            or sess.login_active
            or sess.bookmaker in self._startup_reconciled_non_live
        ):
            return False
        att_tok = _strip_gate_prefix(sess.attention_reason)
        if att_tok in _STARTUP_RECONCILE_FORBIDDEN_REASONS:
            return False
        if sess.manual_vnc_required:
            return att_tok in _STARTUP_RECONCILE_ALLOWED_REASONS
        return True

    @staticmethod
    def _last_login_worked(sess: SessionHealthResult) -> bool:
        """No auto-login failed since the last good state. Read from the DB, so a restart grants no extra attempt."""
        good = max((t for t in (sess.last_keepalive_at, sess.last_login_at) if t is not None), default=None)
        tried = sess.auto_relogin_attempted_at
        # A successful auto-login writes both times equal; a failed one leaves the good time behind.
        return tried is None or (good is not None and tried <= good)

    @classmethod
    def _is_unresolved(cls, sess: SessionHealthResult) -> bool:
        """Parked without proof of logout, gate or a failed login since the last good state."""
        token = _strip_gate_prefix(sess.attention_reason)
        return (
            sess.manual_vnc_required
            and not sess.login_active
            and sess.bookmaker in AUTO_RELOGIN_BOOKMAKERS_SET
            and (token in _INCONCLUSIVE_REASONS or token.startswith(_NOT_SUBMITTED_PREFIX))
            and cls._last_login_worked(sess)
        )

    @staticmethod
    def _login_recoverable(sess: SessionHealthResult) -> bool:
        """A logged-out profile to look at again: for its automatic login, or to report one with an unknown outcome."""
        return (
            sess.bookmaker in AUTO_RELOGIN_BOOKMAKERS_SET
            and not sess.manual_vnc_required
            and not sess.login_active
            and sess.detail != "logout"  # The operator logged out on purpose.
            # A profile that never held a session is the operator's to log in.
            and (sess.last_keepalive_at is not None or sess.last_login_at is not None)
        )

    def _is_due_for_periodic(self, sess: SessionHealthResult, interval_sec: int, now: float) -> bool:
        if sess.login_active or now < self._site_down.get(sess.bookmaker, (0, 0.0))[1]:
            return False
        if self._needs_startup_reconcile(sess):
            return True
        if sess.manual_vnc_required:
            return (self._is_unresolved(sess) and now >= float(sess.auto_relogin_cooldown_until or 0.0)
                    and self._parked_checks.get(sess.bookmaker, 0) < MAX_PARKED_CHECKS)
        if sess.logged_in and sess.bookmaker in self._inconclusive:
            return now >= self._inconclusive[sess.bookmaker][1]
        # The configured 1200 s interval exceeds the 900 s freshness gate.
        # Leave one third for staggering, cold startup and host-pressure deferrals.
        period = min(interval_sec, self._store.max_session_age_sec * 2 / 3)
        if not sess.logged_in or sess.status != PilotSessionStatus.LOGGED_IN:
            if (sess.status != PilotSessionStatus.LOGGED_OUT
                    and _strip_gate_prefix(sess.attention_reason) not in _INCONCLUSIVE_REASONS):
                return False
            # A local deferral never attempted login. Require fresh guest proof before trying it.
            if sess.detail == "guest_relogin_deferred" and sess.keepalive_status.startswith("deferred_"):
                return sess.bookmaker in AUTO_RELOGIN_BOOKMAKERS_SET
            return self._login_recoverable(sess) and (sess.checked_at is None or now - sess.checked_at >= period)
        candidates = [t for t in (sess.checked_at, sess.last_keepalive_at) if t is not None]
        if not candidates:
            return True
        last_touch = sess.checked_at if sess.checked_at is not None else max(candidates)
        return now - last_touch >= period

    def _site_down_too_long(self, bookmaker: str, now: float) -> bool:
        failures = self._site_down.get(bookmaker, (0, 0.0))[0] + 1
        # Keep the count until a real login: later checks of the parked session get no new hour.
        self._site_down[bookmaker] = (min(failures, MAX_SITE_DOWN_RETRIES), now + SITE_DOWN_RETRY_SEC)
        return failures > MAX_SITE_DOWN_RETRIES

    def _can_attempt_relogin(self, cfg_relogin_enabled: bool, sess: SessionHealthResult, now: float) -> tuple[bool, str]:
        if not cfg_relogin_enabled:
            return False, "auto_relogin_disabled"
        if not callable(getattr(self._bridge, "relogin", None)):
            return False, "relogin_unsupported"
        if sess.manual_vnc_required and not self._is_unresolved(sess):
            return False, "manual_vnc_required"
        if not sess.manual_vnc_required and not self._last_login_worked(sess):
            return False, "auto_relogin_outcome_unknown"  # Reserved, then the process died: never submit again blindly.
        # A bookmaker that keeps ending good sessions must not get a login every few minutes either.
        paused_until = max(float(sess.auto_relogin_cooldown_until or 0.0),
                           float(sess.auto_relogin_attempted_at or 0.0) + self._relogin_cooldown_sec)
        if now < paused_until:
            return False, "cooldown_active"
        if self._store.count_auto_logins(sess.bookmaker, since=now - 86400.0) >= MAX_AUTO_LOGINS_PER_DAY:
            return False, "auto_relogin_daily_limit"
        return True, "ok"

    def _execute_single_relogin(
        self,
        bookmaker: str,
        *,
        now: float,
        prev_sess: SessionHealthResult,
    ) -> tuple[dict[str, Any], SessionHealthResult | None, bool]:
        """Execute STRICTLY ONE autofill relogin attempt (0 retries!).

        Returns ``(outcome_dict, updated_session_or_None, telegram_sent)``.
        """
        # Durable before the browser can submit. Only a proven "nothing was sent" gives the attempt back.
        self._store.reserve_auto_login(bookmaker, now_ts=now)
        previous = prev_sess.auto_relogin_attempted_at
        try:
            rel = self._call_bridge_relogin(bookmaker)
        except Exception as exc:
            is_def, def_st, def_reason = self._classify_defer_exc(exc)
            # A process or transport failure can also hit after the submit, so it never proves a clean deferral.
            if is_def and def_reason not in _FORK_BUSY_CODES | _TRANSIENT_GATE_KINDS:
                self._store.release_auto_login(bookmaker, reserved_at=now, previous=previous)
                self._store.record_keepalive_defer(bookmaker, status=def_st, reason=def_reason, now_ts=now)
                return (
                    {
                        "bookmaker": bookmaker,
                        "outcome": def_st,
                        "logged_in": prev_sess.logged_in,
                        "relogin_attempted": False,
                        "manual_vnc_required": prev_sess.manual_vnc_required,
                        "detail": sanitize_pilot_text(def_reason)[:160],
                    },
                    None,
                    False,
                )
            reason = str(getattr(exc, "code", "") or "relogin_error").strip() or "relogin_error"
            # The helper proves it died before the one submit click. Anything else counts as an attempt.
            attempted = not reason.startswith(_NOT_SUBMITTED_PREFIX)
            if not attempted:
                self._store.release_auto_login(bookmaker, reserved_at=now, previous=previous)
            sess_after, halted = self._store.record_relogin_failure(
                bookmaker,
                reason=reason,
                attempted_at=now,
                cooldown_sec=self._relogin_cooldown_sec,
                auto_relogin_attempted=attempted,
                now_ts=now,
            )
            sent = self._notify_vnc_once(
                bookmaker,
                reason,
                auto_relogin_attempted=attempted,
                pilot_halted=halted,
                prev_manual_vnc=prev_sess.manual_vnc_required,
                prev_logged_in=prev_sess.logged_in,
            )
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "manual_vnc_required",
                    "logged_in": False,
                    "relogin_attempted": attempted,
                    "manual_vnc_required": True,
                    "detail": sanitize_pilot_text(reason)[:160],
                },
                sess_after,
                sent,
            )

        is_def, def_st, def_reason = self._is_deferred(rel)
        # Only an explicit "nothing was sent" counts as proof. A reply that does not say so stays an attempt.
        attempted = (bool(rel.get("submit_started") or rel.get("submit_clicks") or rel.get("relogin_attempted"))
                     or not (rel.get("submit_started") is False or rel.get("relogin_attempted") is False))
        clean_defer = (is_def and not attempted
                       and (def_reason not in _FORK_BUSY_CODES or rel.get("submit_started") is False)
                       and not rel.get("needs_attention") and not rel.get("manual_vnc_required")
                       and rel.get("gate_kind") in (None, "", "none"))
        if not attempted:
            self._store.release_auto_login(bookmaker, reserved_at=now, previous=previous)
        if (clean_defer and def_reason in _TRANSIENT_GATE_KINDS | _FORK_BUSY_CODES
                and self._site_down_too_long(bookmaker, now)):
            clean_defer = False
            rel = {"auto_relogin_reason": f"{_NOT_SUBMITTED_PREFIX}{def_reason}", "relogin_attempted": False}
        if clean_defer:
            self._store.record_keepalive_defer(bookmaker, status=def_st, reason=def_reason, now_ts=now)
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": def_st,
                    "logged_in": prev_sess.logged_in,
                    "relogin_attempted": False,
                    "manual_vnc_required": prev_sess.manual_vnc_required,
                    "detail": sanitize_pilot_text(def_reason)[:160],
                },
                None,
                False,
            )

        rel_logged_in = (
            rel.get("logged_in") is True
            and str(rel.get("status") or "").strip().lower() in ("logged_in", "healthy", "ok", "")
            and not bool(rel.get("needs_attention"))
            and not bool(rel.get("manual_vnc_required"))
        )
        if rel_logged_in:
            checked_ts = parse_timestamp_float(rel.get("checked_at")) or now
            if checked_ts > now + 60.0:
                checked_ts = now
            sess_after, _ = self._store.update_session_state(
                bookmaker,
                {
                    "status": "logged_in",
                    "logged_in": True,
                    "needs_attention": False,
                    "attention_reason": None,
                    "currency": rel.get("currency"),
                    "balance_minor": _parse_balance_minor(rel, now),
                    "last_checked_at": checked_ts,
                    "last_login_at": now if attempted else prev_sess.last_login_at,
                    "login_active": False,
                    "last_keepalive_at": now,
                    "keepalive_status": "relogin_ok" if attempted else "ok",
                    "keepalive_reason": "auto_relogin_succeeded" if attempted else "ok",
                    "auto_relogin_status": "ok" if attempted else "idle",
                    "auto_relogin_reason": "ok" if attempted else None,
                    "auto_relogin_attempted_at": now if attempted else prev_sess.auto_relogin_attempted_at,
                    "auto_relogin_cooldown_until": None,
                    "manual_vnc_required": False,
                    "detail": "auto_relogin_succeeded" if attempted else "already_logged_in",
                },
                now_ts=now,
            )
            self.clear_alerted(bookmaker)
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "relogin_ok" if attempted else "ok",
                    "logged_in": True,
                    "relogin_attempted": attempted,
                    "manual_vnc_required": False,
                    "detail": "auto_relogin_succeeded" if attempted else "already_logged_in",
                },
                sess_after,
                False,
            )

        # Any non-logged_in result fails closed: durable cooldown + manual_vnc_required + 1 alert + halt if armed!
        reason = str(
            rel.get("auto_relogin_reason")
            or rel.get("attention_reason")
            or rel.get("gate_kind")
            or rel.get("reason")
            or rel.get("error")
            or "login_failed"
        ).strip() or "login_failed"
        sess_after, halted = self._store.record_relogin_failure(
            bookmaker,
            reason=reason,
            attempted_at=now,
            cooldown_sec=self._relogin_cooldown_sec,
            auto_relogin_attempted=attempted,
            now_ts=now,
        )
        sent = self._notify_vnc_once(
            bookmaker,
            reason,
            auto_relogin_attempted=attempted,
            pilot_halted=halted,
            prev_manual_vnc=prev_sess.manual_vnc_required,
            prev_logged_in=prev_sess.logged_in,
        )
        return (
            {
                "bookmaker": bookmaker,
                "outcome": "manual_vnc_required",
                "logged_in": False,
                "relogin_attempted": attempted,
                "manual_vnc_required": True,
                "detail": sanitize_pilot_text(reason)[:160],
            },
            sess_after,
            sent,
        )

    def _keepalive_one(
        self,
        bookmaker: str,
        *,
        now: float,
        force: bool,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Run keep-alive (and optional 1-attempt relogin) for one bookmaker.

        Returns ``(result_dict_or_None_if_skipped_not_due, executed_browser_call)``.
        """
        # Short DB read ONLY — never hold SQLite locks across socket/browser calls!
        cfg = self._store.get_config()
        sessions = self._store.get_all_sessions()
        sess = sessions[bookmaker]

        if not force and not cfg.auto_keepalive_enabled:
            return None, False

        if cfg.active_attempt_id is not None:
            self._store.record_keepalive_defer(
                bookmaker,
                status="deferred_busy",
                reason="execution_in_progress",
                now_ts=now,
            )
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "deferred_busy",
                    "logged_in": sess.logged_in,
                    "relogin_attempted": False,
                    "manual_vnc_required": sess.manual_vnc_required,
                    "detail": "execution_in_progress",
                },
                False,
            )

        if any(s.login_active for s in sessions.values()):
            self._store.record_keepalive_defer(
                bookmaker,
                status="deferred_busy",
                reason="vnc_login_active",
                now_ts=now,
            )
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "deferred_busy",
                    "logged_in": sess.logged_in,
                    "relogin_attempted": False,
                    "manual_vnc_required": sess.manual_vnc_required,
                    "detail": "vnc_login_active",
                },
                False,
            )

        if not force and not self._is_due_for_periodic(sess, cfg.keepalive_interval_sec, now):
            return None, False

        # Call isolated broker outside any DB transaction!
        try:
            raw = self._call_bridge_keepalive(bookmaker)
        except Exception as exc:
            is_def, def_st, def_reason = self._classify_defer_exc(exc)
            if is_def:
                self._store.record_keepalive_defer(bookmaker, status=def_st, reason=def_reason, now_ts=now)
                return (
                    {
                        "bookmaker": bookmaker,
                        "outcome": def_st,
                        "logged_in": sess.logged_in,
                        "relogin_attempted": False,
                        "manual_vnc_required": sess.manual_vnc_required,
                        "detail": sanitize_pilot_text(def_reason)[:160],
                    },
                    True,
                )
            self._store.record_keepalive_defer(bookmaker, status="error", reason=def_reason, now_ts=now)
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "error",
                    "logged_in": sess.logged_in,
                    "relogin_attempted": False,
                    "manual_vnc_required": sess.manual_vnc_required,
                    "detail": sanitize_pilot_text(def_reason)[:160],
                },
                True,
            )

        warm = raw.get("via_warm_pool") is True
        via = "exec" if warm else "session"
        if not warm:
            self._last_cold_probe_at[bookmaker] = now
        is_def, def_st, def_reason = self._is_deferred(raw)
        if (is_def and sess.detail == "guest_relogin_deferred" and def_reason in _TRANSIENT_GATE_KINDS | _FORK_BUSY_CODES
                and self._site_down_too_long(bookmaker, now)):
            is_def = False
            raw = {"attention_reason": f"{_NOT_SUBMITTED_PREFIX}{def_reason}", "status": "needs_attention"}
        if is_def:
            if (
                bookmaker not in PILOT_BOOKMAKERS_SET
                and not sess.logged_in
                and def_reason in (*_TRANSIENT_GATE_KINDS, "probe_failed")
            ):
                self._startup_reconciled_non_live.add(bookmaker)
            if (sess.keepalive_status, sess.keepalive_reason) != (def_st, def_reason):
                code = def_reason if def_reason in ("mem_low", "mem_guard", "cpu_psi_high", "cpu_psi_guard") else def_st
                log.warning("keepalive %s via=%s deferred=%s", bookmaker, via, code)
            self._store.record_keepalive_defer(bookmaker, status=def_st, reason=def_reason, now_ts=now)
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": def_st,
                    "logged_in": sess.logged_in,
                    "relogin_attempted": False,
                    "manual_vnc_required": sess.manual_vnc_required,
                    "detail": sanitize_pilot_text(def_reason)[:160],
                },
                True,
            )

        raw_status = str(raw.get("status") or "").strip().lower()
        gate = raw.get("gate") if warm else raw.get("gate_kind")
        gate_blocked = bool(raw.get("gate_blocked")) or gate not in (None, "", "none")
        needs_att = bool(raw.get("needs_attention")) or raw_status == "needs_attention" or gate_blocked
        valid = raw.get("bookmaker") == bookmaker and raw.get("ok", True) is True
        logged_in = (valid and not needs_att and raw_status == "logged_in" and raw.get("logged_in") is True
                     and not raw.get("guest_detected") and raw.get("healthy", True) is True)
        guest = (valid and raw_status == "logged_out" and raw.get("logged_in") is False
                 and (raw.get("healthy") is False if warm else raw.get("guest_detected") is True))
        if not logged_in and not guest and not needs_att:
            needs_att = True
            raw = {"attention_reason": "probe_inconclusive"}

        if not logged_in or sess.keepalive_status.startswith("deferred_"):
            last = sess.last_keepalive_at or sess.checked_at
            log_reason = sanitize_pilot_text(
                str(
                    (gate if gate_blocked else None)
                    or raw.get("attention_reason")
                    or raw.get("gate_reason")
                    or raw.get("reason")
                    or raw_status
                    or "unknown"
                )
            )[:80]
            raw_http = raw.get("http_status")
            log_http = raw_http if isinstance(raw_http, int) and not isinstance(raw_http, bool) else "none"
            log.warning(
                "keepalive %s via=%s outcome=%s reason=%s http_status=%s gap_sec=%s",
                bookmaker,
                via,
                "needs_attention" if needs_att else raw_status,
                log_reason,
                log_http,
                int(now - last) if last else "unknown",
            )

        was_unresolved = self._is_unresolved(sess)
        if was_unresolved and not logged_in:
            self._parked_checks[bookmaker] = self._parked_checks.get(bookmaker, 0) + 1
        elif logged_in:
            self._parked_checks.pop(bookmaker, None)
            self._site_down.pop(bookmaker, None)
        token = _strip_gate_prefix((gate if gate_blocked else None) or raw.get("attention_reason") or raw.get("reason"))
        if needs_att and sess.logged_in and not cfg.live_enabled and token in _INCONCLUSIVE_REASONS:
            checks = self._inconclusive.get(bookmaker, (0, 0.0))[0] + 1
            if checks < MAX_INCONCLUSIVE_CHECKS:
                # Keep the last proven state and its age: execution still expires it after 900 s.
                # A cold probe starts a fresh Chromium; Tipsport answered a quick repeat with a WAF page.
                pause = SITE_DOWN_RETRY_SEC if bookmaker == "TipsportSK" and not warm else 60.0 * checks
                self._inconclusive[bookmaker] = (checks, now + pause)
                self._store.record_keepalive_defer(
                    bookmaker, status="deferred_busy", reason=f"recheck_{checks}:{token}", now_ts=now
                )
                return (
                    {
                        "bookmaker": bookmaker,
                        "outcome": "deferred_busy",
                        "logged_in": sess.logged_in,
                        "relogin_attempted": False,
                        "manual_vnc_required": sess.manual_vnc_required,
                        "detail": token,
                    },
                    True,
                )
            if warm and bookmaker == "MonacoBetSK" and not gate_blocked:
                # Before parking on unclear WARM checks, confirm once with a cold read-only probe.
                # Only a positive proof there may report logged_in; an unclear or failed cold
                # check parks exactly as today. The confirm respects the pause between cold probes.
                if now - self._last_cold_probe_at.get(bookmaker, 0.0) < SITE_DOWN_RETRY_SEC:
                    # The pause is still active: look again later, never park unconfirmed.
                    self._inconclusive[bookmaker] = (checks, now + SITE_DOWN_RETRY_SEC)
                    self._store.record_keepalive_defer(
                        bookmaker, status="deferred_busy", reason=f"recheck_{checks}:{token}", now_ts=now
                    )
                    return (
                        {
                            "bookmaker": bookmaker,
                            "outcome": "deferred_busy",
                            "logged_in": sess.logged_in,
                            "relogin_attempted": False,
                            "manual_vnc_required": sess.manual_vnc_required,
                            "detail": token,
                        },
                        True,
                    )
                try:
                    cold = self._bridge.check(bookmaker)
                except Exception:
                    cold = None
                self._last_cold_probe_at[bookmaker] = now
                if isinstance(cold, Mapping):
                    cold_gate = cold.get("gate")
                    cold_gate_kind = (cold_gate.get("kind") if isinstance(cold_gate, Mapping) else cold_gate)
                    if (cold.get("ok", True) is True
                            and cold.get("bookmaker") == bookmaker
                            and cold.get("healthy", True) is True
                            and cold.get("gate_kind") in (None, "", "none")
                            and str(cold.get("status") or "").strip().lower() == "logged_in"
                            and cold.get("logged_in") is True
                            and not cold.get("needs_attention")
                            and not cold.get("guest_detected")
                            and not cold.get("gate_blocked")
                            and cold_gate_kind in (None, "", "none")
                            and cold.get("manual_vnc_required") is not True):
                        raw = dict(cold)
                        logged_in = True
                        needs_att = False
        self._inconclusive.pop(bookmaker, None)

        if logged_in:
            if bookmaker not in PILOT_BOOKMAKERS_SET:
                self._startup_reconciled_non_live.add(bookmaker)
            checked_ts = parse_timestamp_float(raw.get("checked_at")) or now
            if checked_ts > now + 60.0:
                checked_ts = now
            self._store.update_session_state(
                bookmaker,
                {
                    "status": "logged_in",
                    "logged_in": True,
                    "needs_attention": False,
                    "attention_reason": None,
                    "currency": raw.get("currency"),
                    "balance_minor": _parse_balance_minor(raw, now),
                    "last_checked_at": checked_ts,
                    "login_active": False,
                    "last_keepalive_at": now,
                    "keepalive_status": "ok",
                    "keepalive_reason": "ok",
                    "manual_vnc_required": False,
                    "detail": "keepalive_ok",
                },
                now_ts=now,
            )
            self.clear_alerted(bookmaker)
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "ok",
                    "logged_in": True,
                    "relogin_attempted": False,
                    "manual_vnc_required": False,
                    "detail": "ok",
                },
                True,
            )

        is_relogin_eligible = bookmaker in AUTO_RELOGIN_BOOKMAKERS_SET
        if needs_att or (
            guest
            and (
                not is_relogin_eligible
                or (
                    bookmaker not in PILOT_BOOKMAKERS_SET
                    and not sess.logged_in
                    and not force
                    and sess.detail != "guest_relogin_deferred"
                    and not was_unresolved
                    and not self._login_recoverable(sess)
                )
            )
        ):
            # Stake has no verified autofill form. Others get one submitted login per good session, also across restarts.
            is_non_live = bookmaker not in PILOT_BOOKMAKERS_SET
            is_startup_non_live = is_non_live and not sess.logged_in and not was_unresolved
            if is_non_live:
                self._startup_reconciled_non_live.add(bookmaker)
            if is_startup_non_live and guest and not needs_att:
                # Only a proven login or the operator may lift the stop left by a failed login.
                parked = sess.manual_vnc_required
                detail = "logout" if sess.detail == "logout" else "session_logged_out"
                self._store.update_session_state(
                    bookmaker,
                    {
                        "status": "needs_attention" if parked else "logged_out",
                        "logged_in": False,
                        "needs_attention": parked,
                        "attention_reason": sess.attention_reason if parked else None,
                        "last_checked_at": now,
                        "keepalive_status": "logged_out",
                        "keepalive_reason": "session_logged_out",
                        "manual_vnc_required": parked,
                        "detail": detail,
                    },
                    now_ts=now,
                )
                return (
                    {
                        "bookmaker": bookmaker,
                        "outcome": "manual_vnc_required" if parked else "logged_out",
                        "logged_in": False,
                        "relogin_attempted": False,
                        "manual_vnc_required": parked,
                        "detail": detail,
                    },
                    True,
                )
            if not needs_att:
                raw = {"attention_reason": "session_logged_out"}
            reason = str(
                (gate if gate_blocked else None)
                or raw.get("attention_reason")
                or raw.get("reason")
                or "needs_attention"
            ).strip() or "needs_attention"
            if is_startup_non_live:
                self._store.update_session_state(
                    bookmaker,
                    {
                        "status": "needs_attention",
                        "logged_in": False,
                        "needs_attention": True,
                        "attention_reason": reason,
                        "last_checked_at": now,
                        "keepalive_status": "needs_attention",
                        "keepalive_reason": sanitize_pilot_text(reason)[:160],
                        "manual_vnc_required": sess.manual_vnc_required,
                        "detail": sanitize_pilot_text(reason)[:160],
                    },
                    now_ts=now,
                )
                return (
                    {
                        "bookmaker": bookmaker,
                        "outcome": "needs_attention",
                        "logged_in": False,
                        "relogin_attempted": False,
                        "manual_vnc_required": sess.manual_vnc_required,
                        "detail": sanitize_pilot_text(reason)[:160],
                    },
                    True,
                )
            _sess_after, halted = self._store.record_relogin_failure(
                bookmaker,
                reason=reason,
                auto_relogin_attempted=False,
                cooldown_sec=self._relogin_cooldown_sec,
                # The first unclear parking pauses from the last automatic login (none: from now), so logins stay a full cooldown apart.
                cooldown_from=(sess.auto_relogin_attempted_at
                               if token in _INCONCLUSIVE_REASONS and not sess.manual_vnc_required else None),
                now_ts=now,
            )
            self._notify_vnc_once(
                bookmaker,
                reason,
                auto_relogin_attempted=False,
                pilot_halted=halted,
                prev_manual_vnc=sess.manual_vnc_required,
                prev_logged_in=sess.logged_in,
            )
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "manual_vnc_required",
                    "logged_in": False,
                    "relogin_attempted": False,
                    "manual_vnc_required": True,
                    "detail": sanitize_pilot_text(reason)[:160],
                },
                True,
            )

        # Clean logged_out detected -> evaluate Layer B 1-attempt Chrome-autofill auto-relogin
        cfg_fresh = self._store.get_config()
        sess_fresh = self._store.get_session(bookmaker)
        can_relogin, skip_reason = self._can_attempt_relogin(cfg_fresh.auto_relogin_enabled, sess_fresh, now)
        if can_relogin:
            outcome, _sess_after, _sent = self._execute_single_relogin(
                bookmaker,
                now=now,
                prev_sess=sess_fresh,
            )
            if outcome["outcome"] in ("deferred_cpu_psi", "deferred_busy"):
                retries, paused_until = self._site_down.get(bookmaker, (0, 0.0))
                if sess_fresh.manual_vnc_required:
                    # Nothing was tried: the stop and its reason stay. A busy host gets a bounded number of free retries.
                    if now < paused_until or not self._site_down_too_long(bookmaker, now):
                        self._parked_checks[bookmaker] = max(0, self._parked_checks.get(bookmaker, 0) - 1)
                    return outcome, True
                self._site_down[bookmaker] = (retries, max(paused_until, now + SITE_DOWN_RETRY_SEC))
                # The guest result is authoritative even when the subsequent fallback could not start.
                _sess_upd, halted = self._store.update_session_state(
                    bookmaker,
                    {"status": "logged_out", "logged_in": False, "last_checked_at": now,
                     "manual_vnc_required": False, "needs_attention": False, "attention_reason": None,
                     "keepalive_status": outcome["outcome"], "keepalive_reason": outcome["detail"],
                     "detail": "guest_relogin_deferred"},
                    now_ts=now,
                )
                if halted:
                    self._notify_vnc_once(
                        bookmaker,
                        "guest_relogin_deferred",
                        auto_relogin_attempted=False,
                        pilot_halted=True,
                        prev_manual_vnc=sess_fresh.manual_vnc_required,
                        prev_logged_in=sess_fresh.logged_in,
                    )
                outcome["logged_in"] = False
            return outcome, True

        if skip_reason in _LOGIN_STOPS:
            self._park_login_stop(bookmaker, skip_reason, now, sess_fresh)
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "manual_vnc_required",
                    "logged_in": False,
                    "relogin_attempted": False,
                    "manual_vnc_required": True,
                    "detail": skip_reason,
                },
                True,
            )

        if skip_reason in ("cooldown_active", "manual_vnc_required"):
            self._store.update_session_state(
                bookmaker,
                {
                    "status": "needs_attention" if sess_fresh.manual_vnc_required else "logged_out",
                    "logged_in": False,
                    "needs_attention": bool(sess_fresh.manual_vnc_required),
                    "attention_reason": sess_fresh.attention_reason,
                    "last_checked_at": now,
                    "keepalive_status": "logged_out",
                    "keepalive_reason": skip_reason,
                    "auto_relogin_status": "manual_vnc_required" if sess_fresh.manual_vnc_required else "cooldown",
                    "auto_relogin_reason": sess_fresh.auto_relogin_reason or skip_reason,
                    "manual_vnc_required": bool(sess_fresh.manual_vnc_required),
                    "detail": skip_reason,
                },
                now_ts=now,
            )
            return (
                {
                    "bookmaker": bookmaker,
                    "outcome": "manual_vnc_required" if sess_fresh.manual_vnc_required else "logged_out",
                    "logged_in": False,
                    "relogin_attempted": False,
                    "manual_vnc_required": bool(sess_fresh.manual_vnc_required),
                    "detail": skip_reason,
                },
                True,
            )

        # Periodic checks stop after logout. Report the transition even when no live pilot was armed.
        _sess_after, halted = self._store.update_session_state(
            bookmaker,
            {
                "status": "logged_out",
                "logged_in": False,
                "needs_attention": False,
                "attention_reason": None,
                "last_checked_at": now,
                "keepalive_status": "logged_out",
                "keepalive_reason": "session_logged_out",
                "detail": "session_expired_or_logged_out",
            },
            now_ts=now,
        )
        if halted or sess_fresh.logged_in:
            self._notify_vnc_once(
                bookmaker,
                "session_logged_out",
                auto_relogin_attempted=False,
                pilot_halted=halted,
                prev_manual_vnc=sess_fresh.manual_vnc_required,
                prev_logged_in=sess_fresh.logged_in,
            )
        return (
            {
                "bookmaker": bookmaker,
                "outcome": "logged_out",
                "logged_in": False,
                "relogin_attempted": False,
                "manual_vnc_required": False,
                "detail": "session_logged_out",
            },
            True,
        )

    def _reconcile_vnc(self) -> None:
        status = getattr(self._bridge, "login_status", None)
        if not callable(status):
            return
        for bm, sess in self._store.get_all_sessions().items():
            if not sess.login_active:
                continue
            try:
                reply = status(bm)
            except Exception as exc:
                log.warning("VNC status %s unavailable: %s", bm, type(exc).__name__)
                return
            if (isinstance(reply, Mapping) and reply.get("ok") is True
                    and reply.get("schema") == "surebet.phase_b.vnc_login_status.v1"
                    and reply.get("bookmaker") == bm and reply.get("dry_run") is False
                    and reply.get("status") == "inactive" and reply.get("active") is False
                    and reply.get("active_units") == [] and reply.get("vnc_service_active") is False):
                self._store.update_session_state(bm, {
                    "status": "logged_out", "login_active": False, "logged_in": False,
                    "last_checked_at": sess.checked_at, "detail": "vnc_inactive",
                })
                log.warning("VNC %s confirmed inactive; session not verified", bm)

    def run_cycle(
        self,
        *,
        now_ts: float | None = None,
        force: bool = False,
        bookmakers: Sequence[str] | None = None,
        acquire_lock: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Serialize checks. Non-live session books participate only after a confirmed manual login."""
        if bookmakers:
            targets = tuple(validate_session_bookmaker(b) for b in bookmakers)
        else:
            targets = PILOT_BOOKMAKERS
        locked = False
        if acquire_lock:
            if force:
                self._session_lock.acquire()
                locked = True
            else:
                if not self._session_lock.acquire(blocking=False):
                    return {}
                locked = True
        try:
            results: dict[str, dict[str, Any]] = {}
            ran_browser = False
            delay_between = self._manual_stagger_sec if force else self._stagger_sec
            if not force and self._store.get_config().auto_keepalive_enabled:
                self._reconcile_vnc()
                if not bookmakers:
                    targets += tuple(
                        bm
                        for bm in SESSION_BOOKMAKERS
                        if bm not in PILOT_BOOKMAKERS_SET
                        and (
                            (s := self._store.get_session(bm)).logged_in
                            or self._needs_startup_reconcile(s)
                            or self._is_unresolved(s)
                            or s.detail == "guest_relogin_deferred"
                            or self._login_recoverable(s)
                        )
                    )
            for bm in targets:
                if self._stop_event.is_set() and not force:
                    break
                if ran_browser and delay_between > 0:
                    stopped = self._wait_interruptible(delay_between)
                    if stopped and not force:
                        break
                eff_now = float(self._clock()) if now_ts is None else float(now_ts)
                res, did_run = self._keepalive_one(bm, now=eff_now, force=force)
                if res is not None:
                    results[bm] = res
                if did_run:
                    ran_browser = True
            return results
        finally:
            if locked:
                self._session_lock.release()

    def _park_login_stop(
        self, bookmaker: str, reason: str, now: float, prev: SessionHealthResult
    ) -> tuple[SessionHealthResult, bool]:
        """No further automatic login: only a proven login or the operator lifts this. Caller holds the session lock."""
        sess, halted = self._store.record_relogin_failure(
            bookmaker,
            reason=reason,
            cooldown_sec=self._relogin_cooldown_sec,
            auto_relogin_attempted=False,
            now_ts=now,
        )
        return sess, self._notify_vnc_once(
            bookmaker,
            reason,
            auto_relogin_attempted=False,
            pilot_halted=halted,
            prev_manual_vnc=prev.manual_vnc_required,
            prev_logged_in=prev.logged_in,
        )

    def attempt_preexec_relogin(
        self,
        bookmaker: str,
        *,
        now_ts: float | None = None,
    ) -> tuple[SessionHealthResult | None, bool]:
        """Pre-execution hook for ``PilotEngine._preflight_live_sessions`` when ``logged_out`` is observed.

        Returns ``(updated_session_or_None, telegram_alert_sent)``.
        Raises ``PilotDeferError`` if deferred by CPU PSI / MemAvailable / busy lock.
        """
        bm = validate_auto_relogin_bookmaker(bookmaker)
        now = float(self._clock()) if now_ts is None else float(now_ts)
        cfg = self._store.get_config()
        sess = self._store.get_session(bm)
        can_relogin, skip_reason = self._can_attempt_relogin(cfg.auto_relogin_enabled, sess, now)
        if not can_relogin and skip_reason not in _LOGIN_STOPS:
            return None, False

        if not self._session_lock.acquire(blocking=False):
            raise PilotDeferError("single_flight_busy", f"Session keeper lock busy during pre-exec relogin for {bm}")
        try:
            # Re-verify after acquiring lock
            cfg2 = self._store.get_config()
            sess2 = self._store.get_session(bm)
            can2, skip2 = self._can_attempt_relogin(cfg2.auto_relogin_enabled, sess2, now)
            if skip2 in _LOGIN_STOPS:
                return self._park_login_stop(bm, skip2, now, sess2)
            if not can2:
                return None, False
            outcome, updated_sess, tg_sent = self._execute_single_relogin(bm, now=now, prev_sess=sess2)
            if outcome["outcome"] in ("deferred_cpu_psi", "deferred_busy"):
                defer_code = "cpu_psi_guard" if outcome["outcome"] == "deferred_cpu_psi" else "single_flight_busy"
                raise PilotDeferError(defer_code, str(outcome.get("detail") or defer_code))
            return updated_sess, tg_sent
        finally:
            self._session_lock.release()


__all__ = [
    "MIN_PERIODIC_STAGGER_SEC",
    "PilotSessionKeeper",
]
