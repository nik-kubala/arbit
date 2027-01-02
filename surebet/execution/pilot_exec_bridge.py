"""Isolated Unix-socket execution bridge and ArbSearch -> MicroPilotEngine dispatcher (R21.3).

Maintains strict least-privilege isolation between ``surebet-server`` (Inspector) and
``surebet-exec`` (browser execution inside ``surebet-phase-b.slice``):
- ``surebet-server`` NEVER touches ``/var/lib/surebet-phase-b/profiles/*``,
  ``/etc/surebet-phase-b/proxy.json``, or ``/var/lib/surebet-phase-b/audit/*`` directly.
- All browser execution & forensic audit writes cross ``exec-broker.sock`` to
  ``surebet-phase-b-exec-broker.service`` running as ``surebet-exec`` with its own
  independent ``PHASE_B_LIVE_EXECUTION`` environment lock.
- ``PilotArbDispatcher`` runs a single-flight background worker thread fed non-blockingly
  from ``ArbSearch`` updates, never holding SQLite locks or blocking scan cycles.

Pure Python stdlib only. Zero secret leakage.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from hashlib import blake2s
import logging
import math
from pathlib import Path
import re
import socket
from contextlib import ExitStack
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from ..bookmaker_registry import account_access_stopped, account_destination_stopped
from .adapter import CancelStatus, DualProofCancellationEvidence, LegRole, PrepareStatus, TicketStatus
from .journal import BalanceDeltaInsufficientError, StornoConfirmationError, UniqueKeyJSON as json
from .pilot_contracts import (
    NON_LIVE_BOOKMAKERS, LIVE_CAPABILITIES,
    PILOT_BOOKMAKERS,
    SESSION_BOOKMAKERS_SET,
    pilot_pair,
    permits_leg,
    submit_selection_key,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    AuditStepRecorder,
    CancelTicketRequest,
    PilotAnomalyCode,
    PilotAttemptResult,
    PilotAttemptStatus,
    PilotCancelResult,
    PilotCancelStatus,
    PilotError,
    PilotLegInput,
    PilotMode,
    PilotOpportunity,
    PilotPrepareRequest,
    PilotPageBalance,
    PilotPrepareResult,
    PilotSessionStatus,
    PilotSubmitRequest,
    PilotSubmitResult,
    PilotSubmitStatus,
    PilotTicketStatusResult,
    PilotUnavailableError,
    SessionHealthResult,
    TicketStatusRequest,
    _coerce_access_gate_kind,
    _session_verdict,
    session_reason_code,
    session_observation_time,
    _coerce_anomaly_code,
    _coerce_cancel_status,
    _coerce_prepare_status,
    _coerce_submit_status,
    _submit_amount,
    _parse_minor_cents,
    coerce_exact_odds,
    sanitize_pilot_payload,
    sanitize_pilot_text,
)
from .readers.models import refund_error_code
from .state_machine import CancellationProof, CreditFinality, LedgerRefundConfirmation, validate_refund_finality
from .storno import canonical_bookmaker
from . import pilot_settlement
from .pilot_outcome import PRICE_LOSS_CAUSES
from .adapters.submit_trace import PressDeadline
from .adapters.provider_receipts import (ReceiptError, bind_submit_wire, history_proof, pending_delivery,
                                         bind_accepted_history_receipt, proof_receipt)

log = logging.getLogger("surebet.pilot_exec_bridge")

DEFER_BROKER_ERROR_CODES: frozenset[str] = frozenset(
    {
        "cpu_psi_guard",
        "mem_guard",
        "single_flight_busy",
        "live_locked_by_exec_broker_env",
        "exec_broker_unavailable",
        "pilot_halted",
    }
)

# Mirrors the exec-broker's HARD_MAX_CPU_PSI_AVG10; the broker remains the authority and
# re-checks the guard atomically at prepare time. Never raise this ceiling here.
PILOT_BROKER_MAX_CPU_PSI_AVG10 = 35.0

SKIP_REASON_LABELS_SK: dict[str, str] = {
    "diagnostic_identity": "Neoverená / diagnostická identita zápasu",
    "identity_conflict": "Konflikt identity zápasu medzi stávkovkami",
    "identity_expired": "Platnosť overenia identity zápasu vypršala",
    "incompatible_settlement": "Nekompatibilné pravidlá vyhodnotenia (INCOMPATIBLE)",
    "unverified_settlement": "Neoverený settlement (povoliť v nastaveniach pilota)",
    "daily_limit": "Denný limit mikro-pilota (3/deň) bol vyčerpaný",
    "stale_session": "Zastaraná kontrola prihlásenia účtu",
    "session_not_logged_in": "Chýba potvrdené prihlásenie účtu",
    "access_stop": "Prístup k účtu je pozastavený",
    "freshness_stale": "Zastaraný kurz (prekročil limit čerstvosti)",
    "below_min_profit": "Bez kladného zisku po zaokrúhlení na celé € (<= 15 €)",
    "missing_match_url": "Chýba priamy odkaz na zápas",
    "cpu_psi_guard": "Odložené: vysoký CPU PSI na serveri (ochrana Guardu)",
    "mem_guard": "Odložené: nízka dostupná RAM na serveri",
    "single_flight_busy": "Prebieha iný pokus alebo VNC/kontrola relácie",
    "live_locked_by_exec_broker_env": "Exec-broker je zamknutý (PHASE_B_LIVE_EXECUTION=0)",
    "exec_broker_unavailable": "Izolovaný exec-broker nie je dostupný",
    "non_exhaustive_market": "Trh nie je úplný 2-cestný arbitrážny pár",
    "event_already_started": "Zápas už začal (povolený len PREMATCH)",
    "kickoff_too_close": "Príliš blízko výkopu (< 15 s do štartu zápasu)",
    "live_not_allowed": "LIVE zápasy sú v mikro-pilote zakázané",
    "insufficient_balance": "Nedostatočný zostatok na účte pre plánovaný vklad",
    "cooldown_active": "Čakacia doba medzi pokusmi (ochrana CPU PSI)",
    "dry_run_match_cooldown": "Odložené: rovnaký zápas už bol v DRY-RUN skúšaný (odstup medzi pokusmi)",
    "driver_connection_cooldown": "Odložené: cooldown po strate spojenia prehliadača (driver_connection_lost)",
    "dry_run_opp_cooldown": "Príležitosť už bola v DRY-RUN skúšaná (dedup 300s)",
    "missing_native_ids": "Chýbajú natívne ID zápasu / trhu / výberu",
    "master_env_disabled": "Živý režim je zamknutý v prostredí Inspectora (PHASE_B_LIVE_EXECUTION=0)",
    "pilot_halted": "Mikro-pilot je zastavený (HALT)",
    "pilot_mode_off": "Mikro-pilot je vypnutý (OFF)",
    "outside_active_hours": "Mimo aktívnych hodín",
    "snapshot_superseded": "Príležitosť už nie je v aktuálnej snímke",
    "selection_proof_missing": "Chýba potvrdenie presného výberu",
    "conversion_rejected": "Neúplné údaje príležitosti",
    "dispatcher_stopped": "Dispečer Pilota je zastavený",
    "status_unavailable": "Stav Pilota nie je dostupný",
    "dispatch_error": "Chyba odovzdania príležitosti",
    "revalidation_pending": "Čaká sa na potvrdenie kurzov",
    "revalidation_invalidated": "Kontrola kurzov alebo výnosu neprešla",
    "publication_unverified": "Publikácia nie je overená",
    "mode_changed": "Režim Pilota sa počas kontroly zmenil",
    "dry_only_pair": "Táto dvojica je povolená iba v DRY-RUN",
    "other": "Príležitosť nespĺňa podmienky mikro-pilota",
}


class PilotDeferError(PilotError):
    """Non-halting pre-submit defer (e.g. ``cpu_psi_guard``, ``mem_guard``, ``single_flight_busy``)."""

    def __init__(self, code: str, detail: str = "", *, os_errno: int | None = None) -> None:
        super().__init__(str(code or "deferred"), sanitize_pilot_text(detail or code), http_status=503)
        self.os_errno: int | None = os_errno


def classify_skip_reason(blocks: Sequence[str], *, fallback: str = "") -> tuple[str, str]:
    """Map raw ``PilotGate``/``PilotEngine``/broker block codes to ``(reason_code, label_sk)``."""
    cleaned = [str(b or "").strip().lower() for b in blocks if str(b or "").strip()]
    joined = ",".join(cleaned)
    fb = str(fallback or "").strip().lower()

    def _pick(code: str) -> tuple[str, str]:
        return code, SKIP_REASON_LABELS_SK.get(code, SKIP_REASON_LABELS_SK["other"])

    for exact in (
        "access_stop",
        "outside_active_hours",
        "cpu_psi_guard",
        "mem_guard",
        "single_flight_busy",
        "live_locked_by_exec_broker_env",
        "exec_broker_unavailable",
        "missing_match_url",
        "cooldown_active",
        "dry_run_opp_cooldown",
        "dry_run_match_cooldown",
        "driver_connection_cooldown",
        "kickoff_too_close",
    ):
        if exact in cleaned or exact in fb:
            return _pick(exact)

    if any(b in ("identity_conflict", "identity_mismatch", "event_sport_mismatch", "event_start_mismatch", "identity_esport_game_mismatch") for b in cleaned):
        return _pick("identity_conflict")
    if "identity_expired" in cleaned:
        return _pick("identity_expired")
    if any(b in ("identity_unverified", "diagnostic_identity", "identity_missing_leg_teams") for b in cleaned) or "team_" in joined:
        return _pick("diagnostic_identity")
    if "settlement_incompatible" in cleaned or "incompatible_settlement" in cleaned:
        return _pick("incompatible_settlement")
    if "settlement_unverified" in cleaned or "unverified_settlement" in cleaned:
        return _pick("unverified_settlement")
    if any("daily_cap" in b or "daily_limit" in b for b in cleaned):
        return _pick("daily_limit")
    if any(b.startswith("freshness_") or "missing_confirmed_at" in b or "invalid_confirmed_at" in b for b in cleaned):
        return _pick("freshness_stale")
    if any("no_profitable_whole_euro" in b or "below_min_profit" in b for b in cleaned):
        return _pick("below_min_profit")
    if any(b in ("three_way_market_not_exhaustive", "non_exhaustive_market_partition", "same_outcome_not_hedge", "invalid_market_outcomes") for b in cleaned):
        return _pick("non_exhaustive_market")
    if "event_already_started" in cleaned:
        return _pick("event_already_started")
    if "live_not_allowed" in cleaned:
        return _pick("live_not_allowed")
    if any("insufficient_balance" in b for b in cleaned):
        return _pick("insufficient_balance")
    if any("missing_native_ids" in b for b in cleaned):
        return _pick("missing_native_ids")
    if any(b.endswith("_stale") for b in cleaned) or "stale_session" in cleaned:
        return _pick("stale_session")
    if any(b.startswith("session_") for b in cleaned):
        return _pick("session_not_logged_in")
    if "master_env_disabled" in cleaned:
        return _pick("master_env_disabled")
    if "pilot_halted" in cleaned:
        return _pick("pilot_halted")
    if "pilot_mode_off" in cleaned:
        return _pick("pilot_mode_off")
    if cleaned:
        code = cleaned[0]
        return code, SKIP_REASON_LABELS_SK.get(code, f"Preskočené ({code})")
    return _pick("other")


def _dec_or_none(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _finite_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fv = float(val)
        return fv if math.isfinite(fv) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            fv = float(s)
            return fv if math.isfinite(fv) else None
        except ValueError:
            return None
    return None


def _safe_https_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.startswith("https://") or s.startswith("http://"):
        return s
    return None


def _safe_portal_https_url(raw: Any, host: str, path_prefix: str = "/") -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s.startswith("https://"):
        return None
    try:
        parts = urlsplit(s)
    except ValueError:
        return None
    if (
        parts.scheme != "https"
        or parts.hostname != host
        or parts.username is not None
        or parts.password is not None
        or not parts.path.startswith(path_prefix)
    ):
        return None
    return s


def _build_dual_proof_from_dict(
    raw_ev: Any, *, observed_at: Any, completed_at: float,
    ticket_id: str, bookmaker: str, expected_cents: int | None, accepted_at: float | None,
) -> DualProofCancellationEvidence | None:
    if (type(raw_ev) is not dict or set(raw_ev) - {"cancellation_proof", "ledger_refund", "balance_delta"}
            or raw_ev.get("balance_delta") is not None or type(expected_cents) is not int or expected_cents <= 0):
        return None
    # A delayed credit may omit the receipt. Never discard a malformed
    # receipt and silently pair the credit with a previously stored one.
    raw_cp = raw_ev.get("cancellation_proof")
    raw_lr = raw_ev.get("ledger_refund")
    cp = lr = None
    try:
        if raw_cp is not None:
            if type(raw_cp) is not dict or set(raw_cp) != {
                "ticket_id", "bookmaker", "cancellation_ref", "cancelled_at", "evidence_type",
            }:
                return None
            if raw_cp["bookmaker"] not in SESSION_BOOKMAKERS_SET:
                return None
            cp = CancellationProof(
                ticket_id=raw_cp["ticket_id"],
                bookmaker=raw_cp["bookmaker"],
                cancellation_ref=raw_cp["cancellation_ref"],
                cancelled_at=raw_cp["cancelled_at"],
                evidence_type=raw_cp["evidence_type"],
            )
        if raw_lr is not None:
            if type(raw_lr) is not dict or set(raw_lr) != {
                "ticket_id", "bookmaker", "ledger_entry_id", "refunded_cents", "confirmed_at",
                "currency", "source", "direction", "entry_type", "schema", "credit_finality",
                "provider_status", "observed_at", "metadata",
            }:
                return None
            if (raw_lr["bookmaker"] not in SESSION_BOOKMAKERS_SET or type(raw_lr["credit_finality"]) is not str
                    or type(raw_lr["provider_status"]) is not str or raw_lr["metadata"] != {}):
                return None
            # Let the domain type validate the original JSON values, including
            # strict positive integer cents and explicit currency and source.
            lr = LedgerRefundConfirmation(
                ticket_id=raw_lr["ticket_id"],
                bookmaker=raw_lr["bookmaker"],
                ledger_entry_id=raw_lr["ledger_entry_id"],
                refunded_cents=raw_lr["refunded_cents"],
                confirmed_at=raw_lr["confirmed_at"],
                currency=raw_lr["currency"],
                source=raw_lr["source"],
                direction=raw_lr["direction"],
                entry_type=raw_lr["entry_type"],
                schema=raw_lr["schema"],
                credit_finality=CreditFinality(raw_lr["credit_finality"]),
                provider_status=raw_lr["provider_status"],
                observed_at=raw_lr["observed_at"],
            )
        if cp is None and lr is None:
            return None
        validate_refund_finality(
            cp, lr, bookmaker=bookmaker, ticket_id=ticket_id, observed_at=observed_at, received_at=completed_at,
            expected_refund_cents=expected_cents, accepted_at=accepted_at,
        )
    except (KeyError, TypeError, ValueError, OverflowError, StornoConfirmationError, BalanceDeltaInsufficientError):
        return None
    return DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=lr)


def _deserialize_session_health(bookmaker: str, raw: Mapping[str, Any], *, now_ts: float | None = None) -> SessionHealthResult:
    now = time.time() if now_ts is None else float(now_ts)
    gate = _coerce_access_gate_kind(raw.get("gate_kind") or raw.get("gate"))
    status, anom, reason = _session_verdict(raw)
    checked_at = session_observation_time(raw, now, 900)
    if (raw.get("bookmaker", bookmaker) != bookmaker or
            (checked_at is None and status in (PilotSessionStatus.LOGGED_IN, PilotSessionStatus.LOGGED_OUT)) or
            (status == PilotSessionStatus.LOGGED_OUT and (raw.get("logged_in") is not False
                                                         or raw.get("healthy") is not False))):
        status, anom, reason = PilotSessionStatus.NEEDS_ATTENTION, PilotAnomalyCode.UNCERTAIN, "session_unconfirmed"
    eff_in = status == PilotSessionStatus.LOGGED_IN
    needs_att = status == PilotSessionStatus.NEEDS_ATTENTION
    bal_minor = _parse_minor_cents(raw.get("balance_minor")) if eff_in else None
    if not checked_at or "checked_at" not in raw or raw.get("currency") != "EUR":
        bal_minor = None
    return SessionHealthResult(
        bookmaker=bookmaker,
        status=status,
        logged_in=eff_in,
        checked_at=checked_at,
        balance_minor=bal_minor,
        currency="EUR",
        needs_attention=needs_att,
        attention_reason=reason if needs_att else None,
        gate=gate,
        anomaly_code=anom,
        detail=("probe_authenticated" if eff_in and raw.get("reason") == "probe_authenticated"
                else session_reason_code(raw["detail"]) if raw.get("detail") else ""),
    )


class UnixSocketExecClient:
    """Line-delimited JSON RPC client for ``surebet-phase-b-exec-broker.service``."""

    def __init__(self, socket_path: str | Path, *, default_timeout_sec: float = 120.0) -> None:
        self.socket_path = str(socket_path)
        self.default_timeout_sec = float(default_timeout_sec)

    def call(self, payload: Mapping[str, Any], *, timeout_sec: float | None = None, proof=None) -> dict[str, Any]:
        timeout = self.default_timeout_sec if timeout_sec is None else float(timeout_sec)
        wire = (json.dumps(sanitize_pilot_payload(dict(payload)), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        send_started = False
        try:
            # Hold the authorized ledger snapshot through delivery, including
            # the terminal reply or transport failure. A disconnected peer cannot retry.
            with ExitStack() as lease, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(self.socket_path)
                # A failed sendall cannot tell us how much reached the broker.
                send_started = True
                s.sendall(wire)
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    nl = chunk.find(b"\n")
                    if nl != -1:
                        chunks.append(chunk[:nl])
                        if b''.join(chunks) == b'PROOF':
                            ok = False
                            try:
                                ok = proof is not None and proof(lease) is True
                            except Exception:
                                pass
                            s.sendall(b'1\n' if ok else b'0\n')
                            proof = None
                            chunks.clear()
                            continue
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > 4 * 1024 * 1024:
                        raise PilotUnavailableError("exec_broker_response_too_large", "Odpoveď exec-brokera presiahla limit.")
        except PilotError:
            raise
        except socket.timeout as exc:
            raise PilotUnavailableError("exec_broker_timeout", f"Exec-broker timeout ({timeout:.0f}s)") from exc
        except OSError as exc:
            if send_started:
                raise PilotUnavailableError(
                    "exec_broker_delivery_uncertain", "Doručenie požiadavky exec-brokeru je neisté."
                ) from None
            raise PilotDeferError(
                "exec_broker_unavailable",
                "Exec-broker je nedostupný.",
                os_errno=exc.errno,
            ) from None
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            raise PilotUnavailableError("exec_broker_empty_reply", "Exec-broker vrátil prázdnu odpoveď.")
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise PilotUnavailableError("exec_broker_invalid_json", "Exec-broker vrátil neplatný JSON.") from exc
        if not isinstance(data, dict):
            raise PilotUnavailableError("exec_broker_invalid_json", "Exec-broker vrátil neplatný objekt.")
        return data

    def health(self, *, timeout_sec: float = 2.5) -> dict[str, Any]:
        try:
            res = self.call({"op": "health"}, timeout_sec=timeout_sec)
            if res.get("ok") is True:
                return res
            return {"ok": False, "exec_broker_live_allowed": False, "error": res.get("error", "unhealthy")}
        except Exception as exc:
            return {"ok": False, "exec_broker_live_allowed": False, "error": type(exc).__name__}

    def warm_status(self, *, timeout_sec: float = 2.5) -> dict[str, Any]:
        try:
            res = self.call({"op": "warm_status"}, timeout_sec=timeout_sec)
            if res.get("ok") is True:
                return res
            return {"ok": False, "error": res.get("error", "warm_status_failed")}
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__}

    def warm_sync(
        self,
        desired_warm: bool,
        *,
        reason: str = "",
        blocking: bool = False,
        clear_holdoff: bool = False,
        logged_in_bookmakers: Sequence[str] | None = None,
        halted: bool | None = None,
        halted_read_at: float | None = None,
        timeout_sec: float = 45.0,
    ) -> dict[str, Any]:
        eff_timeout = float(timeout_sec) if blocking else min(10.0, float(timeout_sec))
        try:
            payload: dict[str, Any] = {
                "op": "warm_sync",
                "desired_warm": bool(desired_warm),
                "reason": str(reason or ("mode_dry_run" if desired_warm else "mode_off")),
                "blocking": bool(blocking),
            }
            if clear_holdoff:
                payload["clear_holdoff"] = True
            if logged_in_bookmakers is not None:
                payload["logged_in_bookmakers"] = [str(bm) for bm in logged_in_bookmakers]
            if isinstance(halted, bool):
                payload["halted"] = halted
                payload["halted_read_at"] = halted_read_at
            res = self.call(payload, timeout_sec=eff_timeout)
            return res
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__}

    def warm_teardown(
        self,
        *,
        bookmaker: str | None = None,
        reason: str = "teardown_requested",
        holdoff_sec: float | None = None,
        timeout_sec: float = 25.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": "warm_teardown", "reason": str(reason or "teardown_requested")}
        if bookmaker is not None:
            payload["bookmaker"] = str(bookmaker)
        if holdoff_sec is not None:
            payload["holdoff_sec"] = float(holdoff_sec)
        return self.call(payload, timeout_sec=timeout_sec)

    def check_session_health(self, bookmaker: str, *, timeout_sec: float = 45.0) -> dict[str, Any]:
        return self.call(
            {"op": "check_session_health", "bookmaker": str(bookmaker)},
            timeout_sec=max(20.0, float(timeout_sec)),
        )

    def prepare_parallel(
        self,
        attempt_id: str,
        legs: Mapping[str, Mapping[str, Any]],
        *,
        timeout_sec: float = 95.0,
    ) -> dict[str, Any]:
        return self.call(
            {
                "op": "prepare_parallel",
                "attempt_id": str(attempt_id),
                "legs": {str(bk): dict(req) for bk, req in legs.items()},
            },
            timeout_sec=max(30.0, float(timeout_sec)),
        )

    def recheck_prepared_leg(
        self,
        attempt_id: str,
        bookmaker: str,
        *,
        new_stake_eur: int | None = None,
        min_acceptable_odds: Decimal | str | None = None,
        leg: str | None = None,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        req_body: dict[str, Any] = {}
        if new_stake_eur is not None:
            req_body["new_stake_eur"] = int(new_stake_eur)
        if min_acceptable_odds is not None:
            req_body["min_acceptable_odds"] = str(min_acceptable_odds)
        if leg is not None:
            req_body["leg"] = str(leg)
        return self.call(
            {
                "op": "recheck_prepared_leg",
                "attempt_id": str(attempt_id),
                "bookmaker": str(bookmaker),
                "request": req_body,
            },
            timeout_sec=timeout_sec,
        )

    def clear_betslips_and_park(
        self,
        *,
        attempt_id: str | None = None,
        bookmakers: Sequence[str] | None = None,
        park: bool = True,
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": "clear_betslips_and_park", "park": bool(park)}
        if attempt_id:
            payload["attempt_id"] = str(attempt_id)
        if bookmakers is not None:
            payload["bookmakers"] = [str(b) for b in bookmakers]
        try:
            return self.call(payload, timeout_sec=timeout_sec)
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__}


class RemoteExecAuditSession:
    """Proxy ``AuditStepRecorder`` that streams steps/summary over ``exec-broker.sock``."""

    def __init__(
        self,
        client: UnixSocketExecClient,
        attempt_id: str,
        attempt_dir: Path,
        *,
        exec_broker_received_at: float | None = None,
    ) -> None:
        self._client = client
        self._attempt_id = attempt_id
        self._attempt_dir = Path(attempt_dir)
        self.exec_broker_received_at: float | None = exec_broker_received_at
        self._lock = threading.RLock()
        self._closed = False
        self._step_seq = 0

    @property
    def attempt_id(self) -> str:
        return self._attempt_id

    @property
    def attempt_dir(self) -> Path:
        return self._attempt_dir

    def record_step(
        self,
        *,
        bookmaker: str,
        state: str,
        action: str,
        outcome: str,
        leg: str | None = None,
        selector: str | None = None,
        frame_url: str | None = None,
        element_text: str | None = None,
        click_xy: tuple[int, int] | Mapping[str, int] | None = None,
        expected_odds: Decimal | str | None = None,
        observed_odds: Decimal | str | None = None,
        stake_cents: int | None = None,
        ticket_id: str | None = None,
        error_code: str | None = None,
        error: str | None = None,
        before_screenshot: str | None = None,
        after_screenshot: str | None = None,
        marked_screenshot: str | None = None,
        dom_snapshot: str | None = None,
        mark_click: bool | None = None,
        marker_source: str | None = None,
        meta: Mapping[str, Any] | None = None,
        ts: float | str | None = None,
    ) -> dict[str, Any]:
        del mark_click, marker_source
        with self._lock:
            if self._closed:
                return {"step_seq": self._step_seq}
            step_payload = {
                "bookmaker": str(bookmaker),
                "state": str(state),
                "action": str(action),
                "outcome": str(outcome),
                "leg": leg,
                "selector": selector,
                "frame_url": frame_url,
                "element_text": element_text,
                "click_xy": list(click_xy) if isinstance(click_xy, tuple) else click_xy,
                "expected_odds": str(expected_odds) if expected_odds is not None else None,
                "observed_odds": str(observed_odds) if observed_odds is not None else None,
                "stake_cents": stake_cents,
                "ticket_id": ticket_id,
                "error_code": error_code,
                "error": error,
                "before_screenshot": before_screenshot if isinstance(before_screenshot, str) else None,
                "after_screenshot": after_screenshot if isinstance(after_screenshot, str) else None,
                "marked_screenshot": marked_screenshot if isinstance(marked_screenshot, str) else None,
                "dom_snapshot": dom_snapshot if isinstance(dom_snapshot, str) else None,
                "meta": dict(meta or {}),
                "ts": ts,
            }
            resp = self._client.call(
                {"op": "record_step", "attempt_id": self._attempt_id, "step": step_payload},
                timeout_sec=10.0,
            )
            seq = resp.get("step_seq")
            if isinstance(seq, int):
                self._step_seq = seq
            else:
                self._step_seq += 1
            return {"step_seq": self._step_seq}

    def save_screenshot(self, *, step_seq: int, action: str, phase: str, png_bytes: bytes) -> str:
        del step_seq, action, phase, png_bytes
        raise PilotUnavailableError("remote_audit_only", "Screenshots are captured exclusively inside surebet-exec.")

    def save_dom_snapshot(self, *, step_seq: int, action: str, dom_html: str | bytes | None = None) -> str:
        del step_seq, action, dom_html
        raise PilotUnavailableError("remote_audit_only", "DOM snapshots are captured exclusively inside surebet-exec.")

    def write_summary(self, summary: Mapping[str, Any], *, teardown_warm: bool | None = None) -> dict[str, Any]:
        with self._lock:
            raw_dict = dict(summary)
            eff_teardown = (
                bool(teardown_warm)
                if teardown_warm is not None
                else bool(raw_dict.get("halt_triggered", False))
            )
            clean = sanitize_pilot_payload(raw_dict)
            if self._closed:
                return clean if isinstance(clean, dict) else {}
            self._closed = True
            try:
                payload: dict[str, Any] = {
                    "op": "finish_attempt",
                    "attempt_id": self._attempt_id,
                    "summary": clean,
                }
                if eff_teardown:
                    payload["teardown_warm"] = True
                    payload["teardown_reason"] = str(raw_dict.get("error_code") or "pilot_halted")[:120]
                self._client.call(payload, timeout_sec=25.0)
            except Exception as exc:
                log.warning("finish_attempt summary call failed for %s: %s", self._attempt_id, type(exc).__name__)
            return clean if isinstance(clean, dict) else {}

    def close(self, *, teardown_warm: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                payload: dict[str, Any] = {
                    "op": "finish_attempt",
                    "attempt_id": self._attempt_id,
                    "summary": None,
                }
                if teardown_warm:
                    payload["teardown_warm"] = True
                    payload["teardown_reason"] = "pilot_halted"
                self._client.call(payload, timeout_sec=25.0)
            except Exception:
                pass

    def __enter__(self) -> RemoteExecAuditSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class UnixSocketExecAuditStore:
    """Audit store adapter delegating writes to ``exec-broker.sock`` and reads to ``audit_reader``."""

    def __init__(
        self,
        client: UnixSocketExecClient,
        *,
        audit_root: str | Path = "/var/lib/surebet-phase-b/audit",
        audit_reader: Any | None = None,
    ) -> None:
        self._client = client
        self.audit_root = Path(audit_root)
        self._audit_reader = audit_reader

    def start_attempt(
        self,
        *,
        attempt_id: str | None = None,
        started_at: float | None = None,
        dry_run: bool = True,
        pair: tuple[str, str] = PILOT_BOOKMAKERS,
        pilot_plan: dict | None = None,
    ) -> RemoteExecAuditSession:
        from .pilot_audit import generate_attempt_id, validate_attempt_id

        if self._client is None:
            raise PilotDeferError("exec_broker_unavailable", "Exec-broker nie je nakonfigurovaný.")
        ts = time.time() if started_at is None else float(started_at)
        aid = generate_attempt_id(ts) if attempt_id is None else validate_attempt_id(attempt_id)
        v2 = pilot_settlement.is_v2(pilot_plan)
        if (not dry_run or v2) and pilot_settlement.risks(pilot_plan):
            raise PilotDeferError("settlement_proof_missing")
        resp = self._client.call(
            {"op": "start_attempt", "attempt_id": aid, "started_at": ts, "dry_run": dry_run,
             **({"pair": list(pair)} if pair != PILOT_BOOKMAKERS or not dry_run else {}),
             **({"pilot_plan": pilot_plan} if not dry_run or v2 else {})},
            timeout_sec=15.0,
        )
        if not resp.get("ok"):
            err = str(resp.get("error") or "audit_init_failed")
            detail = str(resp.get("detail") or err)
            # A veto at start is definitive: the broker has admitted no attempt.
            if err == "access_stop" or err in DEFER_BROKER_ERROR_CODES:
                raise PilotDeferError(err, detail)
            raise PilotUnavailableError(err, detail)
        expected = "pilot_authorization/v2" if v2 else "financial_approval/v1"
        if not dry_run and (resp.get("ok") is not True or resp.get("attempt_id") != aid
                            or resp.get("dry_run") is not False
                            or resp.get("preflight") != expected):
            raise PilotUnavailableError("approval_invalid", "Chýba potvrdenie finančnej kontroly.")
        adir = Path(str(resp.get("audit_dir") or (self.audit_root / aid)))
        recv_at = _finite_float_or_none(resp.get("exec_broker_received_at"))
        session = RemoteExecAuditSession(self._client, aid, adir, exec_broker_received_at=recv_at)
        session.proxy_revision = resp.get('proxy_revision')
        return session

    def enforce_retention(self, *, protect_attempt_ids: set[str] | frozenset[str] = frozenset()) -> list[str]:
        # Retention is executed inside surebet-exec during finish_attempt.
        del protect_attempt_ids
        return []

    def count_attempts(self) -> int:
        if self._audit_reader is None:
            return 0
        cnt_fn = getattr(self._audit_reader, "count_attempts", None)
        if callable(cnt_fn):
            try:
                val = cnt_fn()
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    return val
            except Exception:
                return 0
        list_fn = getattr(self._audit_reader, "list_attempts", None)
        if callable(list_fn):
            try:
                res = list_fn(limit=1, offset=0)
                if isinstance(res, Mapping) and isinstance(res.get("total"), int):
                    return int(res["total"])
            except Exception:
                return 0
        return 0

    def list_attempts(self, **kwargs: Any) -> dict[str, Any]:
        if self._audit_reader is None:
            raise PilotUnavailableError("unavailable", "Audit reader not configured")
        return self._audit_reader.list_attempts(**kwargs)

    def read_attempt(self, attempt_id: str) -> dict[str, Any]:
        if self._audit_reader is None:
            raise PilotUnavailableError("unavailable", "Audit reader not configured")
        fn = getattr(self._audit_reader, "read_attempt", None) or getattr(self._audit_reader, "get_attempt_detail", None)
        if not callable(fn):
            raise PilotUnavailableError("unavailable", "Audit reader lacks read_attempt")
        return fn(attempt_id)

    def get_attempt_detail(self, attempt_id: str) -> dict[str, Any]:
        return self.read_attempt(attempt_id)

    def read_screenshot_bytes(self, attempt_id: str, filename: str) -> bytes:
        if self._audit_reader is None:
            raise PilotUnavailableError("unavailable", "Audit reader not configured")
        fn = getattr(self._audit_reader, "read_screenshot_bytes", None) or getattr(self._audit_reader, "read_screenshot", None)
        if not callable(fn):
            raise PilotUnavailableError("unavailable", "Audit reader lacks read_screenshot")
        return fn(attempt_id, filename)

    def read_screenshot(self, attempt_id: str, filename: str) -> bytes:
        return self.read_screenshot_bytes(attempt_id, filename)


class UnixSocketBookmakerAdapter:
    """``PilotBookmakerAdapter`` speaking exclusively to ``surebet-phase-b-exec-broker.service``."""

    def __init__(self, bookmaker: str, client: UnixSocketExecClient, *, clock: Callable[[], float] | None = None) -> None:
        canon = canonical_bookmaker(bookmaker)
        if canon not in SESSION_BOOKMAKERS_SET:
            raise ValueError(f"Unsupported pilot bookmaker: {bookmaker!r}")
        self._bookmaker = canon
        self._client = client
        self._clock = clock or time.time

    @property
    def bookmaker(self) -> str:
        return self._bookmaker

    @property
    def adapter_name(self) -> str:
        return f"UnixSocketExecBroker({self._bookmaker})"

    @property
    def is_offline_mock(self) -> bool:
        return False

    @property
    def exec_client(self) -> UnixSocketExecClient:
        return self._client

    @staticmethod
    def build_prepare_payload(request: PilotPrepareRequest) -> dict[str, Any]:
        return {
            "match_url": request.match_url,
            "market": request.market,
            "selection": request.selection or request.outcome,
            "stake_eur": request.stake_eur,
            "min_acceptable_odds": str(request.min_acceptable_odds or request.expected_odds),
            "expected_odds": str(request.expected_odds),
            "selection_id": request.selection_id or None,
            "market_id": request.market_id or None,
            "event_name": request.match_name or None,
            "fixture": request.fixture,
            "leg": request.leg_role.value,
        }

    @staticmethod
    def deserialize_prepare_result(
        bookmaker: str,
        raw: Mapping[str, Any],
        request: PilotPrepareRequest,
    ) -> PilotPrepareResult:
        raw_status = str(raw.get("status") or "UNCERTAIN").strip().upper()
        status = _coerce_prepare_status(raw_status)
        live_odds = _dec_or_none(raw.get("live_odds") or raw.get("observed_odds"))
        max_cents = _parse_minor_cents(raw.get("max_stake_cents"))
        anom = _coerce_anomaly_code(raw.get("anomaly_code"))
        if anom == PilotAnomalyCode.NONE and raw_status in (
            "SESSION_UNHEALTHY",
            "NAVIGATION_ERROR",
            "SELECTION_AMBIGUOUS",
            "ERROR",
        ):
            anom = _coerce_anomaly_code(raw_status)
        sel_open_raw = raw.get("selection_open")
        sel_open = (
            bool(sel_open_raw)
            if isinstance(sel_open_raw, bool)
            else (status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED))
        )
        if status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED) and (
            live_odds is None or not sel_open
        ):
            status = PrepareStatus.UNCERTAIN
            sel_open = False
        if status == PrepareStatus.CAPPED and max_cents is None:
            status = PrepareStatus.UNCERTAIN
            sel_open = False
        observed = raw.get("observed_at")
        if (status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED)
                and (type(observed) not in (int, float) or not 0 < observed < math.inf)):
            status, sel_open = PrepareStatus.UNCERTAIN, False
        obs_at = _finite_float_or_none(observed) or request.requested_at
        dl = raw.get("ticket_storno_deadline_at", raw.get("storno_deadline_at"))
        if "storno_deadline_at" in raw and raw["storno_deadline_at"] != dl:
            raise ValueError("press_deadline_missing")
        if raw.get("max_stake_cents") is not None and max_cents is None:
            raise ValueError("Invalid stake limit")
        meta = dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), Mapping) else {}
        prep_stake_c = _parse_minor_cents(raw.get("stake_cents"))
        meta["prepared_stake_cents"] = prep_stake_c if prep_stake_c is not None else request.stake_cents
        if isinstance(raw.get("session_health"), Mapping):
            meta["session_health"] = dict(raw["session_health"])
        if raw.get("tab_count") is not None:
            meta["tab_count"] = raw.get("tab_count")
        if raw.get("browser_mode") is not None:
            meta["browser_mode"] = raw.get("browser_mode")
        if raw.get("browser_ready_ms") is not None:
            meta["browser_ready_ms"] = raw.get("browser_ready_ms")
        return PilotPrepareResult(
            status=status,
            bookmaker=bookmaker,
            observed_at=obs_at,
            live_odds=live_odds,
            max_stake_cents=max_cents,
            selection_open=sel_open,
            storno_available=raw.get("storno_available") if isinstance(raw.get("storno_available"), bool) else None,
            ticket_storno_deadline_at=dl,
            page_balance=PilotPageBalance.from_wire(raw.get("page_balance")),
            prepare_token=str(raw.get("prepare_token") or f"prep:{request.command_id}"),
            anomaly_code=anom,
            reason=str(raw.get("reason") or raw_status.lower()),
            metadata=meta,
        )

    def _raise_if_broker_error(self, resp: Mapping[str, Any], *, defer_allowed: bool) -> None:
        if resp.get("ok") is True:
            return
        err = str(resp.get("error") or "broker_error")
        detail = str(resp.get("detail") or err)
        if defer_allowed and err in DEFER_BROKER_ERROR_CODES:
            raise PilotDeferError(err, detail)
        raise PilotUnavailableError(err, detail)

    def check_session_health(self, *, timeout_sec: float = 45.0) -> SessionHealthResult:
        resp = self._client.call(
            {"op": "check_session_health", "bookmaker": self._bookmaker},
            timeout_sec=max(20.0, float(timeout_sec)),
        )
        self._raise_if_broker_error(resp, defer_allowed=True)
        h = resp.get("health")
        if not isinstance(h, Mapping):
            raise PilotUnavailableError("invalid_broker_reply", "Chýba health objekt v odpovedi exec-brokera.")
        return _deserialize_session_health(self._bookmaker, h)

    def prepare_leg(
        self,
        request: PilotPrepareRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotPrepareResult:
        del audit
        resp = self._client.call(
            {
                "op": "prepare_leg",
                "attempt_id": request.attempt_id,
                "bookmaker": self._bookmaker,
                "request": self.build_prepare_payload(request),
            },
            timeout_sec=90.0,
        )
        self._raise_if_broker_error(resp, defer_allowed=(request.leg_role == LegRole.LEG1))
        raw = resp.get("result")
        if not isinstance(raw, Mapping):
            raise PilotUnavailableError("invalid_broker_reply", "Chýba prepare_leg result.")
        return self.deserialize_prepare_result(self._bookmaker, raw, request)

    def recheck_prepared_leg(
        self,
        request: PilotPrepareRequest,
        *,
        new_stake_eur: int | None = None,
        min_acceptable_odds: Decimal | None = None,
        audit: AuditStepRecorder | None = None,
    ) -> PilotPrepareResult | None:
        """Fast in-place recheck on already-open prepared tab; returns None if unsupported."""
        del audit
        resp = self._client.recheck_prepared_leg(
            request.attempt_id,
            self._bookmaker,
            new_stake_eur=new_stake_eur,
            min_acceptable_odds=min_acceptable_odds,
            leg=request.leg_role.value,
        )
        if not resp.get("ok"):
            err = str(resp.get("error") or "")
            if err in ("recheck_unsupported", "not_prepared"):
                return None
            self._raise_if_broker_error(resp, defer_allowed=False)
        raw = resp.get("result")
        if not isinstance(raw, Mapping):
            return None
        return self.deserialize_prepare_result(self._bookmaker, raw, request)

    def submit_leg(
        self,
        request: PilotSubmitRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotSubmitResult:
        del audit
        if (request.bookmaker != self._bookmaker or not isinstance(request.leg_role, LegRole)
                or not permits_leg(self._bookmaker, first=request.leg_role == LegRole.LEG1)):
            raise PilotUnavailableError("invalid_bookmaker", "Submit mimo pilotného páru")
        if not dry_run and submit_selection_key(request) is None:
            raise PilotUnavailableError("invalid_submit_identity", "Chýba presná identita výberu.")
        if not dry_run:
            plan = getattr(self, "pilot_plan", None)
            if pilot_settlement.risks(plan) or not callable(getattr(self, "browser_proof", None)):
                raise PilotUnavailableError("approval_invalid", "Chýba platný plán.")
            leg = plan["legs"][0 if request.leg_role == LegRole.LEG1 else 1]
            if (request.armed_token is not None or request.stake_cents != leg["stake_cents"]
                    or request.outcome != leg["native_role" if pilot_settlement.is_v2(plan) else "outcome"]
                    or any(type(v) is not str or not v or v != v.strip() or not v.isprintable()
                           for v in (request.command_id, request.intent_id))
                    or any(getattr(request, k) != leg[k] for k in (
                         "bookmaker", "fixture", "market_id", "selection_id"))):
                raise PilotUnavailableError("approval_mismatch", "Výber je mimo plánu.")
            deadline = getattr(self, "press_deadline", None)
            if (type(deadline) is not PressDeadline or deadline.leg != (1 if request.leg_role == LegRole.LEG1 else 2)
                    or deadline.journal_max_at > request.submitted_at):
                raise PilotUnavailableError("press_deadline_missing", "Chýba platná lehota stisku.")
            authorized = False
            attempted = False

            def authorize(lease):
                nonlocal attempted, authorized
                if attempted:
                    authorized = False
                    return False
                attempted = True
                authorized = self.browser_proof(lease) is True
                return authorized

        resp = self._client.call(
            {
                "op": "submit_leg",
                "attempt_id": request.attempt_id,
                "bookmaker": self._bookmaker,
                "dry_run": bool(dry_run),
                "request": {
                    "intent_id": request.intent_id,
                    "command_id": request.command_id,
                    "fixture": request.fixture,
                    "market_id": request.market_id,
                    "selection_id": request.selection_id,
                    "outcome": request.outcome,
                    "stake_eur": request.stake_eur,
                    "expected_odds": str(request.expected_odds),
                    **({"press_deadline": asdict(deadline)} if not dry_run else {}),
                    "leg": request.leg_role.value,
                },
                **({"pilot_plan": getattr(self, "pilot_plan", None)} if not dry_run else {}),
            },
            timeout_sec=60.0,
            **({"proof": authorize} if not dry_run else {}),
        )
        self._raise_if_broker_error(resp, defer_allowed=(dry_run and request.leg_role == LegRole.LEG1))
        raw = resp.get("result")
        if not isinstance(raw, Mapping):
            raise PilotUnavailableError("invalid_broker_reply", "Chýba submit_leg result.")
        obs = _finite_float_or_none(raw.get("observed_at")) or request.submitted_at
        status = _coerce_submit_status(raw.get("status") or PilotSubmitStatus.UNCERTAIN)
        if not dry_run and status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED, PilotSubmitStatus.REJECTED):
            try:
                if not authorized:
                    raise ReceiptError("receipt_press_count")
                received = self._clock()
                if pilot_settlement.is_v2(plan) and status != PilotSubmitStatus.REJECTED:
                    envelope = dict(raw)
                    reread = envelope.pop("history_reread", None)
                    bound = bind_submit_wire(envelope, request, deadline, received_at=received)
                    # Preserve a proven overfill as an incident. It can never authorize a hedge.
                    if bound.accepted_cents > request.stake_cents:
                        return bound
                    if type(reread) is not dict or set(reread) != {"proof", "original_received_at", "queried_at"}:
                        raise ReceiptError("history_receipt_missing")
                    bind_accepted_history_receipt(
                        [proof_receipt(reread["proof"])], request=request, accepted_result=bound,
                        press_times=(bound.pressed_at,), original_received_at=reread["original_received_at"],
                        queried_at=reread["queried_at"], received_at=received)
                    return bound
                return bind_submit_wire(raw, request, deadline, received_at=received)
            except (TypeError, KeyError, ValueError, ArithmeticError) as exc:
                # Preserve observed spend for manual reconciliation. Never downgrade a
                # malformed refusal to an authoritative negative result.
                status = PilotSubmitStatus.UNCERTAIN
                raw = dict(raw, reason=exc.reason_code if isinstance(exc, ReceiptError) else "receipt_unbound")
        acc_cents = _submit_amount(raw, status, request)
        acc_odds = _dec_or_none(raw.get("accepted_odds"))
        acc_at = _finite_float_or_none(raw.get("accepted_at"))
        anom = _coerce_anomaly_code(raw.get("anomaly_code"))
        if status == PilotSubmitStatus.UNCERTAIN and anom == PilotAnomalyCode.NONE:
            anom = PilotAnomalyCode.UNCERTAIN
        dl = raw.get("ticket_storno_deadline_at", raw.get("storno_deadline_at"))
        pending = None
        if not dry_run and authorized and status == PilotSubmitStatus.UNCERTAIN:
            try:
                pending = pending_delivery(raw, request, deadline, self._clock())
            except ReceiptError:
                pass
        return PilotSubmitResult(
            status=status,
            bookmaker=self._bookmaker,
            observed_at=obs,
            ticket_id=raw.get("ticket_id") if isinstance(raw.get("ticket_id"), str) else None,
            intent_id=raw.get("intent_id"),
            pending_delivery=pending,
            fixture=raw.get("fixture"),
            market_id=raw.get("market_id"),
            selection_id=raw.get("selection_id"),
            outcome=raw.get("outcome"),
            accepted_cents=acc_cents,
            accepted_odds=acc_odds,
            accepted_at=acc_at,
            storno_activated=raw.get("storno_activated"),
            ticket_storno_deadline_at=dl,
            anomaly_code=anom,
            reason=str(raw.get("reason") or ""),
            metadata=dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), Mapping) else {},
        ).bind(request, request.leg_role, raw=raw)

    def cancel_leg_online(
        self,
        request: CancelTicketRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotCancelResult:
        plan = getattr(self, "pilot_plan", None)
        first = PILOT_LEG1_BOOKMAKER
        if pilot_settlement.is_v2(plan):
            legs = plan.get("legs")
            first = (legs[0].get("bookmaker") if type(legs) is list and len(legs) == 2
                     and type(legs[0]) is dict else None)
        if (self._bookmaker != first or request.bookmaker != self._bookmaker
                or not permits_leg(self._bookmaker, first=True)):
            raise PilotUnavailableError("invalid_bookmaker", "Storno mimo prvej pilotnej nohy")
        attempt_id = audit.attempt_id if audit is not None else None
        resp = self._client.call(
            {
                "op": "cancel_leg_online",
                "attempt_id": attempt_id,
                "bookmaker": self._bookmaker,
                "dry_run": bool(dry_run),
                "request": {
                    "ticket_id": request.ticket_id,
                    "expected_refund_cents": request.expected_refund_cents,
                    "expected_stake_cents": request.expected_refund_cents,
                    "accepted_at": request.accepted_at,
                    "requested_at": request.requested_at,
                    "event_start_at": request.event_start_at,
                    "ticket_storno_deadline_at": request.ticket_storno_deadline_at,
                },
            },
            timeout_sec=60.0,
        )
        self._raise_if_broker_error(resp, defer_allowed=False)
        raw = resp.get("result")
        if not isinstance(raw, Mapping):
            raise PilotUnavailableError("invalid_broker_reply", "Chýba cancel_leg_online result.")
        ev = _build_dual_proof_from_dict(
            raw.get("evidence"), observed_at=raw.get("observed_at"), completed_at=self._clock(),
            bookmaker=self._bookmaker, ticket_id=request.ticket_id, expected_cents=request.expected_refund_cents,
            accepted_at=request.accepted_at,
        )
        obs = request.requested_at if ev is None else raw["observed_at"]
        status = _coerce_cancel_status(raw.get("status") or PilotCancelStatus.UNCERTAIN)
        anom = _coerce_anomaly_code(raw.get("anomaly_code"))
        # A receipt alone is not verified. Only CANCELLED may start a bounded read.
        if (ev is not None and status != PilotCancelStatus.CANCELLED) or raw.get("balance_delta_only", False) is not False or (
            status == PilotCancelStatus.CANCELLED and (
                ev is None or not ev.has_cancellation_proof or raw.get("verified") is not ev.has_ledger_refund
                or raw.get("status") not in ("CANCELLED", "STORNO_CONFIRMED")
                or not ev.has_ledger_refund and raw.get("status") != "CANCELLED"
                or raw.get("dry_run", False) is not False or raw.get("anomaly_code", "NONE") != "NONE"
                or raw.get("metadata", {}) != {} or raw.get("balance_delta_cents") is not None
                or set(raw) - {"bookmaker", "ticket_id", "status", "verified", "observed_at", "dry_run", "evidence",
                               "balance_delta_only", "balance_delta_cents", "anomaly_code", "reason", "metadata"}
                or raw.get("bookmaker") != self._bookmaker or raw.get("ticket_id") != request.ticket_id
            )
        ):
            status = PilotCancelStatus.STORNO_UNVERIFIED
            anom = PilotAnomalyCode.STORNO_UNVERIFIED
            ev = None
            obs = request.requested_at
        if status == PilotCancelStatus.STORNO_UNVERIFIED and anom == PilotAnomalyCode.NONE:
            anom = PilotAnomalyCode.STORNO_UNVERIFIED
        elif status == PilotCancelStatus.UNCERTAIN and anom == PilotAnomalyCode.NONE:
            anom = PilotAnomalyCode.UNCERTAIN
        return PilotCancelResult(
            status=status,
            bookmaker=self._bookmaker,
            ticket_id=request.ticket_id,
            observed_at=obs,
            evidence=ev if ev is not None else DualProofCancellationEvidence(),
            anomaly_code=anom,
            reason=str(raw.get("reason") or ""),
            metadata=dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), Mapping) else {},
        )

    def query_ticket_status(
        self,
        request: TicketStatusRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotTicketStatusResult:
        if request.bookmaker != self._bookmaker or not request.ticket_id:
            raise PilotUnavailableError("invalid_request", "Neplatná identita dotazu na tiket.")
        attempt_id = audit.attempt_id if audit is not None else None
        resp = self._client.call(
            {
                "op": "query_ticket_status",
                "attempt_id": attempt_id,
                "bookmaker": self._bookmaker,
                "request": {
                    "ticket_id": request.ticket_id,
                    "expected_refund_cents": request.expected_stake_cents,
                    "expected_stake_cents": request.expected_stake_cents,
                    **({"accepted_at": request.accepted_at} if request.accepted_at is not None else {}),
                    "leg": request.leg_role.value if request.leg_role else None,
                },
            },
            timeout_sec=15.0 if request.for_cancellation else 45.0,
        )
        self._raise_if_broker_error(resp, defer_allowed=False)
        raw = resp.get("result")
        if not isinstance(raw, Mapping):
            raise PilotUnavailableError("invalid_broker_reply", "Chýba query_ticket_status result.")
        try:
            st = TicketStatus(str(raw.get("status") or "UNKNOWN").strip().upper())
        except ValueError:
            st = TicketStatus.UNKNOWN
        if "provider_proof" in raw:
            try:
                proof = history_proof(raw, request, self._clock())
                return PilotTicketStatusResult(
                    status=st, bookmaker=proof.bookmaker, observed_at=proof.observed_at,
                    ticket_id=proof.ticket_id, accepted_cents=proof.accepted_cents,
                    accepted_odds=proof.accepted_odds, accepted_at=proof.accepted_at, provider_proof=proof)
            except (TypeError, KeyError, ValueError, ArithmeticError):
                return PilotTicketStatusResult(status=TicketStatus.UNKNOWN, bookmaker=self._bookmaker,
                    observed_at=request.queried_at, anomaly_code=PilotAnomalyCode.UNCERTAIN,
                    reason="receipt_unbound")
        needs_identity = st not in (TicketStatus.PENDING, TicketStatus.UNKNOWN) or any(
            raw.get(key) is not None for key in ("accepted_stake_cents", "accepted_odds", "accepted_at", "evidence")
        )
        if (
            ("bookmaker" in raw and raw["bookmaker"] != self._bookmaker)
            or ("ticket_id" in raw and raw["ticket_id"] != request.ticket_id)
            or (needs_identity and ("bookmaker" not in raw or "ticket_id" not in raw))
        ):
            return PilotTicketStatusResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self._bookmaker,
                observed_at=request.queried_at,
                anomaly_code=PilotAnomalyCode.UNCERTAIN,
                reason="ticket_status_identity_mismatch",
            )
        raw_ev = raw.get("evidence")
        ev = _build_dual_proof_from_dict(
            raw_ev, observed_at=raw.get("observed_at"), completed_at=self._clock(),
            bookmaker=self._bookmaker, ticket_id=request.ticket_id, expected_cents=request.expected_stake_cents,
            accepted_at=request.accepted_at,
        )
        if (raw_ev is not None or st == TicketStatus.CANCELLED) and (
            ev is None or raw.get("status") != "CANCELLED" or raw.get("balance_delta_only", False) is not False
            or raw.get("anomaly_code", "NONE") != "NONE"
            or set(raw) - {"bookmaker", "ticket_id", "status", "observed_at", "accepted_stake_cents", "accepted_at",
                           "accepted_odds", "dual_proof_confirmed", "balance_delta_only", "anomaly_code", "reason",
                           "evidence", "verified"}
            or raw.get("accepted_stake_cents") is not None and (
                type(raw["accepted_stake_cents"]) is not int or raw["accepted_stake_cents"] != request.expected_stake_cents)
            or raw.get("accepted_at") is not None and (
                type(raw["accepted_at"]) not in (int, float) or raw["accepted_at"] != request.accepted_at)
            or "verified" in raw and raw["verified"] is not (ev.has_cancellation_proof and ev.has_ledger_refund)
            or "dual_proof_confirmed" in raw and raw["dual_proof_confirmed"] is not (
                ev.has_cancellation_proof and ev.has_ledger_refund)
        ):
            return PilotTicketStatusResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self._bookmaker,
                observed_at=request.queried_at,
                anomaly_code=PilotAnomalyCode.UNCERTAIN,
                reason=refund_error_code(raw.get("reason"), fallback="invalid_ticket_status_evidence"),
            )
        return PilotTicketStatusResult(
            status=st,
            bookmaker=self._bookmaker,
            observed_at=_finite_float_or_none(raw.get("observed_at")) or request.queried_at,
            ticket_id=request.ticket_id,
            accepted_cents=_parse_minor_cents(raw.get("accepted_stake_cents")),
            accepted_odds=_dec_or_none(raw.get("accepted_odds")),
            accepted_at=_finite_float_or_none(raw.get("accepted_at")),
            dual_proof=ev,
            anomaly_code=_coerce_anomaly_code(raw.get("anomaly_code")),
            reason=str(raw.get("reason") or ""),
        )


def _is_telegram_alertable(
    raw_opp: Mapping[str, Any],
    *,
    eff_now: float,
    is_live: bool,
    raw_id_conflict: bool,
    id_status: str,
    sett_raw: Any,
    sett_status: Any,
    sett_tiers: Mapping[str, Any] | None,
    ev_start: float | None,
) -> bool:
    if raw_opp.get("telegram_alertable") is False:
        return False
    raw_legs = raw_opp.get("legs")
    leg_live = (
        isinstance(raw_legs, Sequence)
        and not isinstance(raw_legs, (str, bytes))
        and any(isinstance(lg, Mapping) and bool(lg.get("live") or lg.get("is_live")) for lg in raw_legs)
    )
    raw_id_vu = raw_opp.get("identity_valid_until")
    id_vu_f = _finite_float_or_none(raw_id_vu) if raw_id_vu is not None else None
    id_expired = id_status == "expired" or (raw_id_vu is not None and (id_vu_f is None or id_vu_f <= eff_now))
    ev_obj = raw_opp.get("event") if isinstance(raw_opp.get("event"), Mapping) else {}
    ev_tiers = ev_obj.get("settlement_tiers") if isinstance(ev_obj.get("settlement_tiers"), Mapping) else None
    sett_vals = (
        sett_status,
        sett_raw,
        raw_opp.get("settlement_completed"),
        sett_tiers.get("completed") if isinstance(sett_tiers, Mapping) else None,
        sett_tiers.get("postponement") if isinstance(sett_tiers, Mapping) else None,
        ev_obj.get("settlement_status"),
        ev_obj.get("settlement"),
        ev_obj.get("settlement_completed"),
        ev_tiers.get("completed") if ev_tiers is not None else None,
        ev_tiers.get("postponement") if ev_tiers is not None else None,
    )
    has_raw_incomp = any(str(v or "").strip().lower() == "incompatible" for v in sett_vals)
    if (
        is_live
        or leg_live
        or raw_id_conflict
        or id_status in ("conflict", "mismatch", "revoked", "blocked", "rejected", "operator_blocked", "incompatible")
        or id_expired
        or has_raw_incomp
        or (ev_start is not None and ev_start <= eff_now)
        or (raw_opp.get("state") not in (None, "active"))
    ):
        return False

    from ..inspector.telegram_alerts import _alertable_reason, _manual_axes

    opp_dict = raw_opp if isinstance(raw_opp, dict) else dict(raw_opp)
    reason = _alertable_reason(opp_dict, eff_now, manual_review=True)
    if reason is None:
        return True

    # Never override a genuine _alertable_reason rejection on a full Lane.view() envelope.
    has_full_lane_envelope = (
        "state" in raw_opp
        and ("manual_review_until" in raw_opp or "actionable_until" in raw_opp)
    )
    if has_full_lane_envelope:
        return False

    # Compact dicts (without Lane.view() envelope) must still pass strict freshness,
    # future kickoff, axes (when settlement_tiers present), and positive profit checks;
    # caller-supplied telegram_alertable=True never bypasses these checks.
    if reason not in ("no_row", "window_expired", "manual_identity_window"):
        return False
    if ev_start is None or ev_start <= eff_now:
        return False
    if isinstance(sett_tiers, Mapping) and _manual_axes(opp_dict) is None:
        return False
    raw_reval = raw_opp.get("revalidation")
    if not isinstance(raw_reval, Mapping):
        return False
    r_status = str(raw_reval.get("status") or "").strip().lower()
    if r_status not in ("confirmed", "estimated") or raw_reval.get("quotes_fresh") is not True:
        return False
    r_prof = _finite_float_or_none(
        raw_reval.get("confirmed_profit") if r_status == "confirmed" else raw_reval.get("estimated_profit")
    )
    if r_prof is None or r_prof <= 0:
        return False
    max_age = 15.0 if r_prof >= 10.0 else 30.0
    comp_f = _finite_float_or_none(raw_reval.get("completed_at"))
    if comp_f is None or comp_f > eff_now + 5.0 or (eff_now - comp_f) > max_age:
        return False
    r_legs = raw_reval.get("legs")
    if (
        not isinstance(raw_legs, Sequence)
        or isinstance(raw_legs, (str, bytes))
        or not isinstance(r_legs, Sequence)
        or isinstance(r_legs, (str, bytes))
        or len(r_legs) != len(raw_legs)
        or len(r_legs) < 2
    ):
        return False
    for rlg in r_legs:
        if not isinstance(rlg, Mapping):
            return False
        cat_f = _finite_float_or_none(rlg.get("confirmed_at"))
        if cat_f is None or cat_f <= 0 or cat_f > eff_now + 5.0 or (eff_now - cat_f) > max_age:
            return False
    return True


def _pilot_times(raw, now):
    """Both native selections or neither. Ordinary Inspector evidence is market-level."""
    rv = raw.get("revalidation")
    episode = raw.get("active_since")
    if (not isinstance(rv, Mapping) or rv.get("pilot") is not True
            or rv.get("status") not in ("confirmed", "estimated") or rv.get("quotes_fresh") is not True
            or not episode or rv.get("episode_since") != episode or raw.get("live")):
        return None
    proofs = rv.get("legs")
    if not isinstance(proofs, (tuple, list)) or len(proofs) != 2:
        return None
    times = {}
    for leg in raw["legs"]:
        if not isinstance(leg, Mapping) or leg.get("selection_stamped") is not True:
            return None
        book = leg.get("bookmaker")
        proof = next((p for p in proofs if isinstance(p, Mapping) and p.get("bookmaker") == book), None)
        if (not proof or proof.get("status") not in ("fresh_enough", "refreshed")
                or not leg.get("fixture") or proof.get("fixture_id") != leg["fixture"]
                or proof.get("native_role") != leg.get("native_role")
                or leg.get("source") not in ("prematch", "prematch-cdp")
                or any(not leg.get(k) or proof.get(k) != leg[k]
                       for k in ("market_id", "selection_id", "source", "outcome", "price"))):
            return None
        stamp = proof.get("pilot_confirmed_at")
        if (type(stamp) not in (int, float) or not 0 < stamp <= now
                or type(proof.get("selection_confirmed_at")) not in (int, float)
                or not stamp == proof["selection_confirmed_at"] == proof.get("confirmed_at") == proof.get("quote_updated_at")
                or leg.get("quote_updated_at") != stamp or leg.get("confirmed_at") != stamp):
            return None
        times[book] = stamp
    return times if len(times) == 2 else None


def _identity_score(row: Mapping[str, Any]) -> float | None:
    confidence = row.get("match_confidence")
    score = confidence.get("score") if isinstance(confidence, Mapping) else None
    if type(score) not in (int, float) or not 0 <= score <= 100:
        return None
    return float(score)


def _entry_block(row: Mapping[str, Any], now: float) -> str | None:
    """V2 considers the native observation before publication. It cannot revive a veto."""
    if row.get("state") != "active" or row.get("live") or not row.get("key"):
        return "inactive"
    if any(row.get(k) for k in ("identity_conflict", "identity_blocked", "operator_blocked",
                                "identity_mismatch", "pending_recheck")):
        return "identity_conflict"
    if (_identity_score(row) or 0) < 60:
        return "identity_score_below_floor"
    rv = row.get("revalidation") or {}
    if not isinstance(rv, Mapping) or rv.get("status") == "invalidated":
        return "revalidation_invalidated"
    since = _finite_float_or_none(row.get("active_since"))
    if not since or not 0 < since <= now:
        return "snapshot_superseded"
    for leg in row.get("legs") or ():
        if not isinstance(leg, Mapping) or leg.get("source") not in ("prematch", "prematch-cdp"):
            return "selection_proof_missing"
        stamp = _finite_float_or_none(leg.get("observed_at"))
        if not stamp or not 0 < stamp <= now:
            return "selection_observation_invalid"
        if not all(leg.get(k) for k in ("fixture", "market_id", "selection_id", "outcome")):
            return "selection_proof_missing"
    return None


def arb_opp_to_pilot_opportunity(
    raw_opp: Mapping[str, Any],
    *,
    now_ts: float | None = None, live_mode=False, pilot_v2: bool = False,
) -> PilotOpportunity | None:
    """Convert an approved preparation pair without modifying identity or settlement."""
    if not isinstance(raw_opp, Mapping):
        return None
    eff_now = _finite_float_or_none(now_ts) or _finite_float_or_none(raw_opp.get("pilot_dispatched_at")) or time.time()
    raw_legs = raw_opp.get("legs")
    if not isinstance(raw_legs, Sequence) or isinstance(raw_legs, (str, bytes)) or len(raw_legs) != 2:
        return None

    canon_books: list[str] = []
    for lg in raw_legs:
        if not isinstance(lg, Mapping):
            return None
        try:
            canon_books.append(canonical_bookmaker(str(lg.get("bookmaker") or "")))
        except Exception:
            return None
    if not pilot_pair(canon_books, dry_run=True):
        return None

    ev = raw_opp.get("event") if isinstance(raw_opp.get("event"), Mapping) else {}
    sport = str(ev.get("sport") or raw_opp.get("sport") or "").strip()
    home = str(ev.get("home") or raw_opp.get("home") or "").strip()
    away = str(ev.get("away") or raw_opp.get("away") or "").strip()
    league = str(ev.get("league") or raw_opp.get("competition") or "").strip()
    ev_start = _finite_float_or_none(ev.get("start") if ev.get("start") is not None else raw_opp.get("event_start_at"))
    detected_at = _finite_float_or_none(raw_opp.get("detected_at"))
    is_live = bool(raw_opp.get("live") or ev.get("live") or raw_opp.get("is_live"))
    market = str(raw_opp.get("market") or "").strip()
    opp_id = str(raw_opp.get("key") or raw_opp.get("opportunity_id") or f"arb:{ev.get('id') or 'x'}:{market}").strip()
    match_name = f"{home} - {away}" if (home and away) else str(raw_opp.get("label") or opp_id).strip()

    # Preserve raw identity classification verbatim (NEVER weaken or upgrade diagnostic/provisional
    # or downgrade explicit conflict/mismatch/operator-blocked states!)
    raw_id_verified = raw_opp.get("identity_verified") is True
    raw_id_provisional = raw_opp.get("identity_provisional") is True
    raw_id_blocked = bool(raw_opp.get("identity_blocked") or raw_opp.get("operator_blocked"))
    raw_klass = str(raw_opp.get("klass") or "").strip().lower()
    raw_id_status = str(raw_opp.get("identity_status") or "").strip().lower()
    raw_id_conflict = bool(raw_opp.get("identity_conflict")) or raw_klass == "conflict"
    _HARD_BAD_ID = ("conflict", "mismatch", "revoked", "blocked", "rejected", "operator_blocked", "incompatible")
    if raw_id_conflict:
        id_status = "conflict"
        id_verified = False
    elif raw_id_blocked or raw_klass in _HARD_BAD_ID:
        id_status = raw_klass if raw_klass in _HARD_BAD_ID else "blocked"
        id_verified = False
    elif raw_id_status:
        id_status = raw_id_status
        id_verified = raw_id_verified and id_status == "verified" and not raw_id_provisional
    elif raw_id_verified and not raw_id_provisional and raw_klass not in ("provisional", "diagnostic"):
        id_status = "verified"
        id_verified = True
    elif raw_klass == "diagnostic" or raw_opp.get("diagnostic") is True:
        id_status = "diagnostic"
        id_verified = False
    elif raw_id_provisional or raw_klass == "provisional":
        id_status = "provisional"
        id_verified = False
    else:
        id_status = "unverified"
        id_verified = False

    proof_times = _pilot_times(raw_opp, eff_now)
    if pilot_v2 and (_entry_block(raw_opp, eff_now) or id_status in _HARD_BAD_ID):
        return None

    # Preserve raw settlement classification verbatim
    sett_tiers = raw_opp.get("settlement_tiers") if isinstance(raw_opp.get("settlement_tiers"), Mapping) else None
    sett_raw = raw_opp.get("settlement")
    sett_status = raw_opp.get("settlement_status")
    sett_completed = (
        sett_tiers.get("completed") if sett_tiers is not None else raw_opp.get("settlement_completed")
    )

    legs_out: list[PilotLegInput] = []
    for lg, cbm in zip(raw_legs, canon_books):
        price_dec = _dec_or_none(lg.get("price"))
        price_val: Any = price_dec if price_dec is not None else str(lg.get("price") or "0")
        leg_start = _finite_float_or_none(lg.get("native_start"))
        if leg_start is None:
            leg_start = _finite_float_or_none(lg.get("event_start_at"))
        if leg_start is None:
            leg_start = ev_start
        conf_at = proof_times[lg["bookmaker"]] if proof_times else None
        url_fields = ("hud_event_url", "match_url", "event_link", "url")
        fid_str = str(lg.get("fixture") or "").strip()
        if cbm == "Tipos":
            from ..bookmakers.tipos.mapping import event_url
            expected_url = event_url(fid_str)
            # ArbSearch appends c + the native category (xxNNN) to the event path.
            match_url = next((lg[k] for k in url_fields if lg.get(k)), expected_url)
            if (not expected_url or not isinstance(match_url, str)
                    or not re.fullmatch(re.escape(expected_url) + r"(?:cxx[0-9]+)?", match_url)):
                return None
        elif cbm == "Synottip":
            expected_base = f"https://sport.synottip.sk/zapas/{fid_str}" if fid_str.isdigit() else None
            raw_extra = lg.get("extra") if isinstance(lg.get("extra"), Mapping) else {}
            cat_id = str(raw_extra.get("category_id") or "").strip()
            fallback_url = (
                f"{expected_base}c{cat_id}"
                if expected_base and re.fullmatch(r"xx[0-9]+", cat_id)
                else expected_base
            )
            cand = next((lg[k] for k in url_fields if lg.get(k)), None)
            if (
                isinstance(cand, str)
                and expected_base
                and re.fullmatch(re.escape(expected_base) + r"(?:cxx[0-9]+)?", cand.strip())
            ):
                match_url = cand.strip()
            elif expected_base is None and (portal_url := _safe_portal_https_url(cand, "sport.synottip.sk", "/zapas/")):
                match_url = portal_url
            else:
                match_url = fallback_url
        elif cbm == "MonacoBetSK":
            match_url = next(
                (u for k in url_fields if (u := _safe_portal_https_url(lg.get(k), "kurzy.monacobet.sk", "/"))),
                "https://kurzy.monacobet.sk/kurzy",
            )
        elif cbm == "TipsportSK":
            match_url = next(
                (u for k in url_fields if (u := _safe_portal_https_url(lg.get(k), "www.tipsport.sk", "/kurzy/zapas/"))),
                None,
            )
        elif cbm == "Stake":
            match_url = next(
                (u for k in url_fields if (u := _safe_portal_https_url(lg.get(k), "stake.com", "/sports/"))),
                None,
            )
        else:
            match_url = next((url for k in url_fields if (url := _safe_https_url(lg.get(k)))), None)
        if match_url and cbm == PILOT_LEG1_BOOKMAKER and "ifortuna.sk/" in match_url and "filter=" not in match_url:
            match_url = f"{match_url}{'&' if '?' in match_url else '?'}filter=all&tab=offer"
        elif cbm == PILOT_LEG2_BOOKMAKER and fid_str.isdigit() and (not match_url or "/tipovanie/zapas/" not in match_url):
            match_url = f"https://www.nike.sk/tipovanie/zapas/{fid_str}"
        obs_at = conf_at or _finite_float_or_none(lg.get("observed_at")) or _finite_float_or_none(lg.get("updated"))
        lg_home = str(lg.get("home") or "").strip()
        lg_away = str(lg.get("away") or "").strip()
        lg_event_name = str(lg.get("event_name") or "").strip() or (
            f"{lg_home} - {lg_away}" if (lg_home and lg_away) else ""
        )
        sem = deepcopy(dict(lg["semantics"])) if isinstance(lg.get("semantics"), Mapping) else None
        legs_out.append(
            PilotLegInput(
                bookmaker=cbm,
                price=price_val,
                outcome=str(lg.get("outcome") or "").strip(),
                fixture=str(lg.get("fixture") or "").strip(),
                market_id=str(lg.get("market_id") or "").strip(),
                selection_id=str(lg.get("selection_id") or "").strip(),
                confirmed_at=conf_at,
                status=str(lg.get("status") or "open").strip().lower() or "open",
                currency=str(lg.get("currency") or "EUR").strip().upper() or "EUR",
                semantics=sem,
                event_start_at=leg_start,
                is_live=bool(lg.get("live") or lg.get("is_live") or is_live),
                storno_verified=LIVE_CAPABILITIES[cbm].online_cancel_supported if live_mode or pilot_v2 else cbm not in NON_LIVE_BOOKMAKERS,
                storno_activated=LIVE_CAPABILITIES[cbm].online_cancel_supported if live_mode or pilot_v2 else cbm not in NON_LIVE_BOOKMAKERS,
                match_url=match_url,
                event_name=lg_event_name,
                home=lg_home,
                away=lg_away,
                sport=str(lg.get("sport") or sport).strip(),
                league=str(lg.get("native_competition") or lg.get("league") or league).strip(),
                market_name=str(lg.get("market_name") or "").strip(),
                selection_name=str(lg.get("selection_name") or "").strip(),
                type_id=str(lg.get("type_id") or "").strip(),
                rules_version=lg.get("rules_version"),
                native_role=lg.get("native_role"),
                native_orientation=lg.get("native_orientation", "same") if pilot_v2 else "same",
                observed_at=obs_at,
            )
        )

    return PilotOpportunity(
        opportunity_id=opp_id,
        sport=sport,
        market=market,
        legs=tuple(legs_out),
        home=home,
        away=away,
        match_name=match_name,
        competition=league,
        event=deepcopy(dict(ev)) if ev else None,
        detected_at=detected_at,
        pilot_dispatched_at=_finite_float_or_none(raw_opp.get("pilot_dispatched_at")),
        event_start_at=ev_start,
        is_live=is_live,
        settlement=str(sett_raw).strip() if isinstance(sett_raw, str) else None,
        settlement_status=str(sett_status).strip() if isinstance(sett_status, str) else None,
        settlement_completed=str(sett_completed).strip() if isinstance(sett_completed, str) else None,
        settlement_tiers=dict(sett_tiers) if sett_tiers else None,
        settlement_proof=deepcopy(raw_opp.get("settlement_proof")),
        settlement_risk_codes=deepcopy(raw_opp.get("settlement_risk_codes")),
        settlement_conflict=(
            pilot_settlement.publication_conflict(raw_opp, **({"pilot_v2": True} if pilot_v2 else {}))
            or (not pilot_v2 and proof_times is None)
            or (proof_times is not None and any(
                pilot_settlement.confirmation_conflict(leg, proof, **({"pilot_v2": True} if pilot_v2 else {}))
                for leg in raw_legs for proof in raw_opp["revalidation"]["legs"]
                if proof["bookmaker"] == leg["bookmaker"]))
            or raw_opp.get("market") != market or raw_opp.get("sport", sport) != sport
            or raw_opp.get("competition", league) != league
            or any(any(raw.get(k) != getattr(leg, k) for k in (
                "bookmaker", "type_id", "market_id", "fixture", "selection_id", "outcome", "sport"))
                or raw.get("native_competition", raw.get("league")) != leg.league
                or raw.get("league", leg.league) != leg.league
                for raw, leg in zip(raw_legs, legs_out))
        ),
        identity_verified=id_verified,
        identity_status=id_status,
        identity_conflict=raw_id_conflict,
        identity_valid_until=_finite_float_or_none(raw_opp.get("identity_valid_until")),
        extra={
            "identity_score": _identity_score(raw_opp),
            **({"pilot_policy": raw_opp.get("pilot_policy")} if pilot_v2 else {}),
            "profit": _finite_float_or_none(raw_opp.get("profit")),
            "klass": raw_klass,
            "group_key": str(raw_opp.get("group_key") or opp_id).strip(),
            "active_since": _finite_float_or_none(raw_opp.get("active_since")),
            "actionable_until": _finite_float_or_none(raw_opp.get("actionable_until")),
            "telegram_alertable": _is_telegram_alertable(
                raw_opp,
                eff_now=eff_now,
                is_live=is_live,
                raw_id_conflict=raw_id_conflict,
                id_status=id_status,
                sett_raw=sett_raw,
                sett_status=sett_status,
                sett_tiers=sett_tiers,
                ev_start=ev_start,
            ),
        },
    )


def _dispatch_identity(row):
    """Continuous proof identity, ignoring re-render time and object identity."""
    rv = row.get("revalidation") or {}
    return (row.get("pilot_policy"), _identity_score(row), row.get("active_since"), rv.get("generation"), rv.get("fingerprint"), rv.get("status"),
            rv.get("completed_at"), row.get("publication_verified"), row.get("actionable_until"),
            deepcopy(pilot_settlement.publication_scope(row)),
            deepcopy(pilot_settlement.selection_scope(rv.get("legs"))),
            tuple(tuple(l.get(k) for k in ("bookmaker", "source", "fixture", "market_id", "selection_id",
                                           "native_role", "native_orientation", "outcome", "price", "confirmed_at"))
                        for l in row["legs"]))


def _episode_tag(key, since) -> str:
    """Correlate skips with local history without logging names or raw opportunity keys."""
    from .live_policy import episode_id
    return episode_id(key, since)


class PilotArbDispatcher:
    """Single-flight non-blocking dispatcher connecting ``ArbSearch`` -> ``PilotEngine``."""

    def __init__(
        self,
        engine: Any,
        *,
        attempt_cooldown_sec: float = 30.0,
        dry_run_attempt_cooldown_sec: float | None = None,
        dry_run_opp_dedup_sec: float | None = None,
        dry_run_match_spacing_sec: float = 120.0,
        skip_dedup_sec: float = 30.0,
        require_match_urls: bool = True,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._engine = engine
        self._attempt_cooldown_sec = max(0.0, float(attempt_cooldown_sec))
        self._dry_run_attempt_cooldown_sec = (
            min(30.0, self._attempt_cooldown_sec)
            if dry_run_attempt_cooldown_sec is None
            else max(0.0, float(dry_run_attempt_cooldown_sec))
        )
        self._dry_run_match_spacing_sec = max(0.0, float(dry_run_match_spacing_sec))
        self._dry_run_opp_dedup_sec = (
            (0.0 if self._attempt_cooldown_sec == 0.0 else 300.0)
            if dry_run_opp_dedup_sec is None
            else max(0.0, float(dry_run_opp_dedup_sec))
        )
        self._skip_dedup_sec = max(0.0, float(skip_dedup_sec))
        self._require_match_urls = bool(require_match_urls)
        self._clock = clock or time.time

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: list[dict[str, Any]] = []
        self._ended: deque[dict[str, Any]] = deque(maxlen=1024)
        self._snapshot_seq = 0
        self._current = {}
        self._skip_lock = threading.Lock()
        self._is_current = None
        self._has_work = False
        self._stop = False
        self._busy = False
        self._last_attempt_finished_ts: float = 0.0
        self._last_dry_opp_attempted: dict[str, float] = {}
        self._last_dry_match_attempted: dict[str, float] = {}
        self._last_skip_seen: dict[tuple[str, float | None, str, str], float] = {}
        self._thread: threading.Thread | None = None

    def pilot_v2_enabled(self) -> bool:
        from .pilot_contracts import PILOT_POLICY_V2
        get = getattr(getattr(self._engine, "store", None), "get_config", None)
        return callable(get) and getattr(get(), "pilot_policy", None) == PILOT_POLICY_V2

    def is_running(self) -> bool:
        with self._lock:
            return not self._stop and self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="pilot-arb-dispatcher",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        with self._cond:
            self._stop = True
            stopped, self._pending = self._pending, []
            ended, self._ended = self._ended, deque(maxlen=self._ended.maxlen)
            self._current.clear()
            self._has_work = False
            self._is_current = None
            self._cond.notify_all()
            th = self._thread
        self._record_ended(ended)
        for row in stopped:
            self._raw_skip(row, "dispatcher_stopped")
        if th is not None and th.is_alive():
            th.join(timeout=timeout)

    def _decision(self, row, mode, status, reason, now):
        from .live_policy import observation
        store = getattr(self._engine,'store',None)
        if not hasattr(store,'decision'):
            return
        if isinstance(row, PilotOpportunity):
            key, since, match, market = row.opportunity_id,row.extra.get('active_since'),row.resolved_match_name(),row.market
            legs = [dict(bookmaker=l.bookmaker, expected_odds=str(l.price),
                         **observation(l.outcome, l.confirmed_at, since)) for l in row.legs]
        else:
            key, since = str(row.get('key') or ''), _finite_float_or_none(row.get('active_since'))
            legs = [dict(bookmaker=l.get('bookmaker') if l.get('bookmaker') in SESSION_BOOKMAKERS_SET else 'unknown',
                         expected_odds=_finite_float_or_none(l.get('price')),
                         **observation(l.get("outcome"), l.get("confirmed_at"), since))
                    for l in (row.get('legs') or ()) if isinstance(l,Mapping)]
            event = row.get('event') if isinstance(row.get('event'),Mapping) else {}
            match = ' – '.join(str(event.get(side) or row.get(side) or '') for side in ('home','away'))
            market = str(row.get('market') or '')
        store.decision(key,since,mode,status,reason,now,match,market,legs)

    def enqueue_ended(self, row: Mapping[str, Any]) -> None:
        """May run under ArbSearch._lock. No SQLite here or dependence on a later scan."""
        snapshot = {k: row.get(k) for k in ("key", "active_since", "invalid_at", "end_cause", "market", "censored")}
        snapshot["event"] = dict(row.get("event") or {})
        snapshot["legs"] = [{k: l.get(k) for k in ("bookmaker", "price", "confirmed_at", "outcome")}
                            for l in (row.get("legs") or ()) if isinstance(l, Mapping)]
        with self._cond:
            if not self._stop:
                self._ended.append(snapshot)
                self._cond.notify()

    def _record_ended(self, ended: deque[dict[str, Any]]) -> None:
        for row in ended:
            try:
                cause = row.get("end_cause") or "closed"
                if row.get("censored") or cause == "censored_close":
                    status = "CENSORED"
                elif cause in PRICE_LOSS_CAUSES or cause == "native_price":
                    status = "ENDED"
                else:
                    status = "INTERRUPTED"
                self._decision(row, "AUTO", status, cause, row["invalid_at"])
            except Exception as exc:
                log.warning("Pilot episode history unavailable: %s", type(exc).__name__)

    def record_revalidation(self, rv: Mapping[str, Any]) -> None:
        legs = rv.get("legs") or ()
        if rv.get("status") != "refreshing" and legs:
            if len(legs) != 2 or not all(isinstance(leg, Mapping) for leg in legs):
                return
            try:
                books = [canonical_bookmaker(leg.get("bookmaker")) for leg in legs]
            except (TypeError, ValueError):
                return
            if not pilot_pair(books, dry_run=True):
                return
        record = getattr(getattr(self._engine, "store", None), "record_revalidation", None)
        if record is not None:
            record(rv)

    def _access_stopped(self, book: str) -> bool:
        keeper = getattr(self._engine, "session_keeper", None)
        return account_access_stopped(book, getattr(keeper, "access_stopped", None))

    def _opportunity_stopped(self, opp: PilotOpportunity) -> bool:
        return any(self._access_stopped(leg.bookmaker) or account_destination_stopped(leg.match_url)
                   for leg in opp.legs)

    def notify_opportunities(self, opps: Sequence[Mapping[str, Any]], *, snapshot_seq: int | None = None,
                             is_current: Callable[[str], bool] | None = None) -> None:
        """Replace the full Lane A snapshot, including empty withdrawals, outside ArbSearch._lock."""
        fn_candidates: list[dict[str, Any]] = []
        rejected = []
        refreshing = []
        decisions = []
        from .pilot_contracts import PILOT_POLICY_V2
        observed_at = self._clock()
        v2 = self.pilot_v2_enabled() if opps else False
        for opp in opps:
            if not isinstance(opp, Mapping):
                continue
            decisions.append((opp, "DETECTED", ""))
            if opp.get("state") not in (None, "active"):
                decisions.append((opp, "SKIP", "inactive"))
                continue
            legs = opp.get("legs")
            if not isinstance(legs, Sequence) or isinstance(legs, (str, bytes)) or len(legs) != 2:
                decisions.append((opp, "SKIP", "unsupported_leg_count"))
                continue
            bks: set[str] = set()
            for lg in legs:
                if isinstance(lg, Mapping):
                    try:
                        bks.add(canonical_bookmaker(str(lg.get("bookmaker") or "")))
                    except Exception:
                        pass
            if pilot_pair(bks, dry_run=True):
                if any(self._access_stopped(b) for b in bks):
                    rejected.append((opp, "access_stop"))
                    continue
                if v2 != (opp.get("pilot_policy") == PILOT_POLICY_V2):
                    rejected.append((opp, "policy_changed"))
                    continue
                if v2:
                    block = _entry_block(opp, observed_at)
                    if block or is_current is None:
                        rejected.append((opp, block or "snapshot_superseded"))
                        continue
                elif not _pilot_times(opp, self._clock()):
                    rv = opp.get("revalidation") or {}
                    if rv.get("status") == "refreshing":
                        # A scan during an in-flight job is not an execution decision.
                        # Still withdraw the old proof, including during DRY_RUN cooldown.
                        if rv.get("episode_since") == opp.get("active_since"):
                            refreshing.append(dict(rv, opp_key=opp.get("key")))
                    else:
                        reason = "revalidation_invalidated" if rv.get("status") == "invalidated" else "selection_proof_missing"
                        rejected.append((opp, reason))
                    continue  # still deliver the full withdrawal, without waking an execution worker
                if opp.get("pilot_dispatched_at") is None:
                    opp = dict(opp, pilot_dispatched_at=float(self._clock()))
                fn_candidates.append(deepcopy(opp))
            else:
                decisions.append((opp, "SKIP", "unsupported_pair"))
        with self._cond:
            if self._stop or (snapshot_seq is not None and snapshot_seq <= self._snapshot_seq):
                decisions.clear()
                refreshing.clear()
                rejected = [(o, "dispatcher_stopped" if self._stop else "snapshot_superseded") for o in fn_candidates]
            else:
                self._snapshot_seq = snapshot_seq if snapshot_seq is not None else self._snapshot_seq + 1
                current = {}
                for o in fn_candidates:
                    key, identity = o.get("key"), _dispatch_identity(o)
                    old = self._current.get(key)
                    current[key] = old if old and old[0] == identity else (identity, self._snapshot_seq)
                for old in self._pending:
                    key = old.get("key")
                    if self._current.get(key) != current.get(key):
                        rejected.append((old, "snapshot_superseded"))
                self._current = current
                self._pending = fn_candidates
                self._is_current = is_current if fn_candidates else None
                self._has_work = bool(fn_candidates)
                if self._has_work:
                    self._cond.notify()
        # Neither the search lock nor the snapshot condition may be held across SQLite I/O.
        for row, status, reason in decisions:
            self._decision(row, "AUTO", status, reason, observed_at)
        for rv in refreshing:
            self.record_revalidation(rv)
        for row, reason in rejected:
            self._raw_skip(row, reason)

    def _raw_skip(self, row, reason, mode="AUTO", now=None):
        self._decision(row,mode,'SKIP',reason,self._clock() if now is None else now)
        self._persist_skip(str(row.get("key") or ""), _finite_float_or_none(row.get("active_since")),
                           mode, (reason,), reason, self._clock() if now is None else now,
                           match_name="", sport=str((row.get("event") or {}).get("sport") or ""),
                           market=str(row.get("market") or ""), roi_pct=_finite_float_or_none(row.get("profit")))

    def _record_skip_dedup(
        self,
        *,
        opp: PilotOpportunity,
        mode: str,
        blocks: Sequence[str],
        detail: str,
        now: float,
    ) -> None:
        self._decision(opp,mode,'SKIP',','.join(str(b) for b in blocks) or classify_skip_reason(blocks,fallback=detail)[0],now)
        self._persist_skip(opp.opportunity_id, opp.extra.get("active_since"), mode, blocks, detail, now,
                           match_name=opp.resolved_match_name(), sport=opp.sport, market=opp.market,
                           roi_pct=_finite_float_or_none(opp.extra.get("profit")))

    def _persist_skip(self, opportunity_key, since, mode, blocks, detail, now, **fields):
        reason, label = classify_skip_reason(blocks, fallback=detail)
        tag = _episode_tag(opportunity_key, since)
        key = (opportunity_key, since, mode, reason)
        with self._skip_lock:
            prev = self._last_skip_seen.get(key)
            if prev is not None and 0 <= now - prev < self._skip_dedup_sec:
                return
            try:
                self._engine.record_skip(
                    opportunity_key=opportunity_key, episode_tag=tag, episode_since=since,
                    mode=mode, reason_code=reason, reason_label_sk=label, detail=detail or ",".join(blocks),
                    skipped_at=now, dedup_sec=self._skip_dedup_sec, **fields)
            except Exception as exc:
                log.warning("Pilot record_skip failed episode=%s reason=%s error=%s", tag, reason, type(exc).__name__)
                return
            if self._skip_dedup_sec > 0:
                if len(self._last_skip_seen) >= 1024 and key not in self._last_skip_seen:
                    self._last_skip_seen.pop(next(iter(self._last_skip_seen)))
                self._last_skip_seen[key] = now

    def process_batch(self, candidates: Sequence[Mapping[str, Any]], *, now_ts: float | None = None,
                      snapshot_seq: int | None = None, is_current: Callable[[str], bool] | None = None) -> PilotAttemptResult | None:
        """Synchronously evaluate approved pairs (max 1 execution)."""
        now = self._clock() if now_ts is None else float(now_ts)
        try:
            st = self._engine.get_status(now_ts=now)
        except Exception as exc:
            log.warning("PilotArbDispatcher get_status error: %s, deferred=%d", type(exc).__name__, len(candidates))
            for row in candidates:
                self._raw_skip(row, "status_unavailable", "UNKNOWN", now)
            return None
        mode = str(st.get("mode") or "off")
        run_mode = "LIVE" if mode == PilotMode.LIVE.value else "DRY_RUN"

        from .pilot_contracts import PILOT_POLICY_V2
        v2 = st.get("pilot_policy") == PILOT_POLICY_V2
        active_hours = st.get("active_hours")
        dry_24x7_bypass = not v2 and (
            run_mode == "DRY_RUN" and st.get("dry_run") is True
            and st.get("live_enabled") is not True and st.get("master_env_live_allowed") is not True
        )
        outside_hours = (not dry_24x7_bypass and isinstance(active_hours, Mapping)
                         and active_hours.get("enabled") is True and active_hours.get("in_window") is False)

        # Sort eligible/verified & highest ROI candidates first so we execute the best opportunity first.
        parsed: list[tuple[tuple[int, float], PilotOpportunity]] = []
        policy = self._engine.store.live_policy() if run_mode == 'LIVE' else None
        grant = None
        grant_error = None
        for raw in candidates:
            if v2 != (raw.get("pilot_policy") == PILOT_POLICY_V2):
                self._raw_skip(raw, "policy_changed", run_mode, now)
                continue
            if v2:
                block = _entry_block(raw, now)
                if block or is_current is None:
                    self._raw_skip(raw, block or "snapshot_superseded", run_mode, now)
                    continue
            opp = arb_opp_to_pilot_opportunity(raw, now_ts=now, live_mode=run_mode == "LIVE", pilot_v2=v2)
            if opp is None:
                self._raw_skip(raw, "conversion_rejected", run_mode, now)
                continue
            if self._stop or mode not in (PilotMode.DRY_RUN.value, PilotMode.LIVE.value):
                reason = "pilot_halted" if mode == PilotMode.HALTED.value else "pilot_mode_off"
                self._raw_skip(raw, "dispatcher_stopped" if self._stop else reason, mode.upper(), now)
                continue
            if outside_hours:
                win_lbl = str(active_hours.get("window_label") or "08:00 – 00:00")
                self._record_skip_dedup(opp=opp, mode=run_mode, blocks=("outside_active_hours",),
                                        detail=f"Mimo aktívnych hodín ({win_lbl} Europe/Bratislava)", now=now)
                continue
            reval = raw.get("revalidation") or {}
            reason = None
            if self._opportunity_stopped(opp):
                reason = "access_stop"
            elif run_mode == "LIVE" and any(l.bookmaker not in st.get("enabled_books", LIVE_CAPABILITIES) for l in opp.legs):
                reason = "book_disabled"
            elif not v2 and reval.get("status") == "refreshing":
                reason = "revalidation_pending"
            elif reval.get("status") == "invalidated":
                reason = "revalidation_invalidated"
            elif not v2 and run_mode == "LIVE" and (
                is_current is None or raw.get("publication_verified") is not True or reval.get("pilot") is not True
                or raw.get("actionable") is not True or not opp.identity_verified
                or (opp.extra["actionable_until"] or 0) <= now
                or reval.get("status") != "confirmed" or reval.get("guarantee_verified") is not True
                or reval.get("quotes_fresh") is not True or opp.extra["active_since"] is None
                or reval.get("episode_since") != opp.extra["active_since"]
            ):
                reason = "publication_unverified"
            elif not v2 and any(leg.confirmed_at is None for leg in opp.legs):
                reason = "selection_proof_missing"
            if reason:
                self._record_skip_dedup(opp=opp, mode=run_mode, blocks=(reason,), detail=reason, now=now)
                continue
            roi = _finite_float_or_none(opp.extra.get("profit")) or 0.0
            if run_mode == 'LIVE' and not v2:
                from . import live_policy as live
                from .pilot_contracts import PilotConflictError
                a,b = opp.legs
                if grant is None and grant_error is None:
                    try:
                        grant = self._engine._micro_grant()
                    except PilotConflictError as exc:
                        grant_error = exc.code
                        self._engine.force_pilot_off(grant_error)
                if grant_error:
                    self._record_skip_dedup(opp=opp, mode=run_mode, blocks=(grant_error,), detail='', now=now)
                    continue
                limit = live.cap(policy, (a.bookmaker,b.bookmaker))
                try:
                    sizing = (live.net_allocation(a.price, b.price, min(2, limit), policy['min_roi_bp'], **grant.terms)
                              if grant else live.allocation(a.price, b.price, limit, policy['min_roi_bp']))
                except live.NetVeto as exc:
                    self._record_skip_dedup(opp=opp, mode=run_mode, blocks=(exc.reason_code,), detail='', now=now)
                    continue
                if not sizing:
                    self._record_skip_dedup(opp=opp, mode=run_mode, blocks=('rounded_roi_floor',), detail='', now=now)
                    continue
                roi = live.Fraction(sizing[2], sizing[0]+sizing[1])
            prio = (1 if opp.identity_verified else 0, roi)
            parsed.append((prio, opp))
        parsed.sort(key=lambda item: item[0], reverse=True)

        if not parsed:
            return None

        def defer_remaining(start: int, reason: str, detail: str = "") -> None:
            for i in range(start, len(parsed)):
                self._record_skip_dedup(opp=parsed[i][1], mode=run_mode, blocks=(reason,),
                                        detail=detail or reason, now=now)

        eff_cooldown = self._dry_run_attempt_cooldown_sec if run_mode == "DRY_RUN" else 0

        probe = getattr(self._engine, "broker_dispatch_block_reason", None) if run_mode == "DRY_RUN" else None
        for index, (_prio, opp) in enumerate(parsed):
            if self._require_match_urls:
                missing_urls = [lg.bookmaker for lg in opp.legs if not _safe_https_url(lg.match_url)]
                if missing_urls:
                    self._record_skip_dedup(
                        opp=opp,
                        mode=run_mode,
                        blocks=("missing_match_url",),
                        detail=f"Chýba match_url pre {', '.join(missing_urls)}",
                        now=now,
                    )
                    continue

            opp_key = str(opp.extra.get("group_key") or opp.opportunity_id)
            if run_mode == "DRY_RUN" and self._dry_run_opp_dedup_sec > 0:
                prev_opp = self._last_dry_opp_attempted.get(opp_key, 0.0)
                if prev_opp > 0 and (now - prev_opp) < self._dry_run_opp_dedup_sec:
                    rem_opp = self._dry_run_opp_dedup_sec - (now - prev_opp)
                    self._record_skip_dedup(
                        opp=opp,
                        mode=run_mode,
                        blocks=("dry_run_opp_cooldown",),
                        detail=f"DRY-RUN dedup {rem_opp:.0f}s",
                        now=now,
                    )
                    continue

            if run_mode == "DRY_RUN" and self._dry_run_match_spacing_sec > 0:
                match_key = opp.resolved_match_name()
                prev_match = self._last_dry_match_attempted.get(match_key, 0.0)
                if prev_match > 0 and (now - prev_match) < self._dry_run_match_spacing_sec:
                    rem_match = self._dry_run_match_spacing_sec - (now - prev_match)
                    self._record_skip_dedup(
                        opp=opp,
                        mode=run_mode,
                        blocks=("dry_run_match_cooldown",),
                        detail=f"DRY-RUN odstup {rem_match:.0f}s pre ten istý zápas",
                        now=now,
                    )
                    continue

            if eff_cooldown > 0 and self._last_attempt_finished_ts > 0:
                rem = eff_cooldown - (now - self._last_attempt_finished_ts)
                if rem > 0:
                    self._record_skip_dedup(
                        opp=opp,
                        mode=run_mode,
                        blocks=("cooldown_active",),
                        detail=f"Cooldown {rem:.0f}s medzi pokusmi",
                        now=now,
                    )
                    continue

            # Probe only after cheap gates. An empty/newer snapshot can arrive during this I/O.
            if callable(probe):
                try:
                    block = probe()
                except Exception:
                    block = None  # advisory; broker enforces both guards at prepare
                probe = None
                if isinstance(block, str) and block:
                    defer_remaining(index, block)
                    return None
                if now_ts is None:
                    now = self._clock()
                try:
                    current_mode = self._engine.get_status(now_ts=now).get("mode")
                except Exception:
                    current_mode = None
                if current_mode != mode:
                    defer_remaining(index, "mode_changed")
                    return None

            def dispatch_stopped() -> bool:
                with self._lock:
                    return self._stop

            def claim(at: float, *, guard_drain=False) -> bool:
                if v2 and not self.pilot_v2_enabled():
                    return False
                if guard_drain:
                    # The normal queue withdraws on producer silence. Only ArbSearch
                    # can distinguish that from an actual revocation of this selection.
                    return (v2 and run_mode == "LIVE" and not self._opportunity_stopped(opp)
                            and is_current(opp.opportunity_id, guard_drain=True) is True
                            and not dispatch_stopped())
                if not v2 and run_mode == 'LIVE' and (not at < opp.extra['actionable_until'] or not all(
                        type(l.confirmed_at) in (float,int) and 0 < l.confirmed_at <= at for l in opp.legs)):
                    return False
                if is_current is not None and not is_current(opp.opportunity_id):
                    return False
                with self._lock:
                    if self._stop:
                        return False
                    if snapshot_seq is None or snapshot_seq == self._snapshot_seq:
                        return True
                    current = self._current.get(opp.opportunity_id)
                    return current is not None and current[1] <= snapshot_seq <= self._snapshot_seq

            if now_ts is None:
                now = self._clock()
            if not claim(now):
                self._record_skip_dedup(opp=opp, mode=run_mode, blocks=("snapshot_superseded",), detail="", now=now)
                continue
            if self._opportunity_stopped(opp):
                self._record_skip_dedup(opp=opp, mode=run_mode, blocks=("access_stop",), detail="", now=now)
                continue
            try:
                res = self._engine.execute_opportunity(opp, now_ts=now_ts, record_active_hours_skip=False,
                                                       expected_mode=mode, dispatch_claim=claim,
                                                       dispatch_stopped=dispatch_stopped)
            except Exception:
                defer_remaining(index, "dispatch_error")
                raise
            if res.allowed:
                finished = float(now) if now_ts is not None else self._clock()
                self._last_attempt_finished_ts = finished
                if run_mode == "DRY_RUN":
                    self._last_dry_opp_attempted[opp_key] = finished
                    self._last_dry_match_attempted[opp.resolved_match_name()] = finished
                    if len(self._last_dry_match_attempted) > 256:
                        cutoff_m = finished - max(60.0, self._dry_run_match_spacing_sec * 2.0)
                        self._last_dry_match_attempted = {
                            k: v for k, v in self._last_dry_match_attempted.items() if v >= cutoff_m
                        }
                    if len(self._last_dry_opp_attempted) > 256:
                        cutoff = finished - max(60.0, self._dry_run_opp_dedup_sec * 2.0)
                        self._last_dry_opp_attempted = {
                            k: v for k, v in self._last_dry_opp_attempted.items() if v >= cutoff
                        }
                        if len(self._last_dry_opp_attempted) > 256:
                            newest = sorted(
                                self._last_dry_opp_attempted.items(),
                                key=lambda kv: kv[1],
                                reverse=True,
                            )[:256]
                            self._last_dry_opp_attempted = dict(newest)
                log.info(
                    "Pilot %s attempt %s finished: status=%s episode=%s",
                    res.mode, res.attempt_id, res.status.value,
                    _episode_tag(opp.opportunity_id, opp.extra["active_since"]),
                )
                defer_remaining(index + 1, "single_flight_busy")
                return res

            # A reserved defer consumes the gap in either mode, never the successful-opportunity dedup.
            if getattr(res, "attempt_id", ""):
                self._last_attempt_finished_ts = now if now_ts is not None else self._clock()
            if run_mode == "DRY_RUN" and getattr(res, "attempt_id", ""):
                finished = self._last_attempt_finished_ts
                self._last_dry_match_attempted[opp.resolved_match_name()] = finished
                if len(self._last_dry_match_attempted) > 256:
                    cutoff_m = finished - max(60.0, self._dry_run_match_spacing_sec * 2.0)
                    self._last_dry_match_attempted = {
                        k: v for k, v in self._last_dry_match_attempted.items() if v >= cutoff_m
                    }

            # Cleanly record why this candidate was skipped (never silent!)
            self._record_skip_dedup(
                opp=opp,
                mode=run_mode,
                blocks=res.blocks,
                detail=res.reason,
                now=now,
            )
            for block in res.blocks:
                if block in ("cpu_psi_guard", "mem_guard", "single_flight_busy", "daily_cap_reached", "outside_active_hours"):
                    defer_remaining(index + 1, block)
                    return res
            if getattr(res, "attempt_id", ""):
                defer_remaining(index + 1, "single_flight_busy")
                return None
        return None

    def trigger_dry_run_for_opportunity(
        self,
        raw_opp: Mapping[str, Any],
        *,
        now_ts: float | None = None,
        allow_when_off: bool = False,
        is_current: Callable[[str], bool] | None = None,
    ) -> PilotAttemptResult:
        """Run one explicit DRY-RUN. V2 needs the native snapshot's own currentness check."""
        from .pilot_contracts import PILOT_POLICY_V2

        now = self._clock() if now_ts is None else float(now_ts)
        v2 = self.pilot_v2_enabled()
        if v2 != (raw_opp.get("pilot_policy") == PILOT_POLICY_V2):
            self._raw_skip(raw_opp, "policy_changed", "DRY_RUN", now)
            raise ValueError("policy_changed")
        if v2 and not callable(is_current):
            self._raw_skip(raw_opp, "snapshot_superseded", "DRY_RUN", now)
            raise ValueError("snapshot_superseded")
        opp = arb_opp_to_pilot_opportunity(raw_opp, now_ts=now, pilot_v2=v2)
        if opp is None:
            self._raw_skip(raw_opp, "conversion_rejected", "DRY_RUN", now)
            raise ValueError("Unsupported dry-run pair")
        if self._opportunity_stopped(opp):
            self._raw_skip(raw_opp, "access_stop", "DRY_RUN", now)
            return PilotAttemptResult(
                attempt_id="", execution_id="", mode="DRY_RUN", status=PilotAttemptStatus.ABORTED,
                execution_state=None, allowed=False, blocks=("access_stop",), reason="access_stop",
            )
        if not v2 and any(leg.confirmed_at is None for leg in opp.legs):
            self._raw_skip(raw_opp, "selection_proof_missing", "DRY_RUN", now)
            raise ValueError("selection_proof_missing")

        def claim(_at: float) -> bool:
            if not self.pilot_v2_enabled() or is_current(opp.opportunity_id) is not True:
                return False
            with self._lock:
                return not self._stop

        try:
            result = self._engine.execute_opportunity(
                opp, now_ts=now_ts, record_active_hours_skip=False,
                allow_single_dry_run_when_off=allow_when_off is True,
                expected_mode=None if allow_when_off is True else PilotMode.DRY_RUN.value,
                **({"dispatch_claim": claim} if v2 else {}),
            )
        except Exception:
            self._raw_skip(raw_opp, "dispatch_error", "DRY_RUN", now)
            raise
        if not result.allowed:
            self._record_skip_dedup(opp=opp, mode="DRY_RUN", blocks=result.blocks, detail=result.reason, now=now)
        return result

    def _worker_loop(self) -> None:
        last_warm_sync_mono = 0.0
        while True:
            with self._cond:
                while not self._has_work and not self._ended and not self._stop:
                    self._cond.wait(timeout=2.0)
                    now_m = time.monotonic()
                    if now_m - last_warm_sync_mono >= 15.0:
                        break
                if self._stop:
                    return
                batch = self._pending
                ended, self._ended = self._ended, deque(maxlen=self._ended.maxlen)
                seq, current = self._snapshot_seq, self._is_current
                self._pending = []
                self._is_current = None
                self._has_work = False
                self._busy = True
            try:
                if batch:
                    self.process_batch(batch, snapshot_seq=seq, is_current=current)
                elif (now_m := time.monotonic()) - last_warm_sync_mono >= 15.0:
                    last_warm_sync_mono = now_m
                    sync_fn = getattr(self._engine, "sync_warm_pool", None)
                    if callable(sync_fn):
                        sync_fn(blocking=False)
            except Exception as exc:
                log.warning("PilotArbDispatcher worker error: %s: %s", type(exc).__name__, sanitize_pilot_text(str(exc)))
            finally:
                self._record_ended(ended)
                with self._lock:
                    self._busy = False


__all__ = [
    "DEFER_BROKER_ERROR_CODES",
    "PilotArbDispatcher",
    "PilotDeferError",
    "RemoteExecAuditSession",
    "SKIP_REASON_LABELS_SK",
    "UnixSocketBookmakerAdapter",
    "UnixSocketExecAuditStore",
    "UnixSocketExecClient",
    "arb_opp_to_pilot_opportunity",
    "classify_skip_reason",
]
