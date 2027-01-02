"""Crash-safe SQLite WAL durable state store for the R21 micro-pilot engine.

Persists pilot configuration, circuit-breaker STOP halt latch, per-bookmaker
session snapshots (FortunaSK / NikeSK), in-flight exclusion lock, and DST-safe
``Europe/Bratislava`` daily cap (3/day).

Hard safety lock on boot (R21 lock #4):
- Persists ``today_count``, ``halted`` latch, ``max_stake_eur``,
  ``allow_unverified_pilot``, and session snapshots durably across restarts.
- ALWAYS resets ``live_enabled = False`` on fresh boot/init
  (``reset_live_on_boot=True`` default) so a deploy/restart NEVER auto-arms live betting.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from . import live_policy as live
from .pilot_contracts import (
    CRITICAL_HALT_ANOMALIES,
    PILOT_ACTIVE_HOURS_SKIP_REASON,
    PILOT_BOOKMAKERS,
    LIVE_CAPABILITIES,
    has_accessible_live_pair,
    PILOT_HARD_MAX_STAKE_CENTS,
    PILOT_DRY_PAIRS,
    PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC,
    PILOT_HARD_DAILY_LIMIT,
    PILOT_HARD_MAX_STAKE_EUR,
    PILOT_KEEPALIVE_STAGGER_SEC,
    PILOT_KEEPALIVE_STATUSES,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PILOT_MAX_KEEPALIVE_INTERVAL_SEC,
    PILOT_MIN_KEEPALIVE_INTERVAL_SEC,
    PILOT_MIN_STAKE_EUR,
    PILOT_MODE_LABELS_SK,
    PILOT_POLICY_LEGACY,
    PILOT_POLICY_V2,
    PILOT_V2_LIMITS,
    PILOT_RELOGIN_COOLDOWN_SEC,
    PILOT_RELOGIN_STATUSES,
    PILOT_STATUS_SCHEMA,
    PILOT_TIMEZONE,
    SESSION_BOOKMAKERS,
    PilotAnomalyCode,
    PilotAttemptStatus,
    PilotConflictError,
    PilotMode,
    PilotPreconditionError,
    PilotSessionStatus,
    PilotUnavailableError,
    PilotValidationError,
    SessionHealthResult,
    _session_verdict,
    session_observation_time,
    active_hours_window_for_service_day,
    compute_active_hours_offset,
    is_dry_only_pair,
    is_pilot_env_live_allowed,
    login_safe_reason,
    READ_ONLY_HOLDS,
    STARTUP_RECONCILE_REASONS,
    MAX_AUTO_LOGINS_PER_DAY,
    parse_timestamp_float,
    pilot_service_day,
    require_finite_ts,
    sanitize_pilot_payload,
    sanitize_pilot_text,
    session_reason_code,
    validate_auto_relogin_bookmaker,
    validate_pilot_bookmaker,
    validate_session_bookmaker,
)
from .pilot_outcome import classify_attempt, summarize_outcomes
from .policy import bratislava_day_bounds, bratislava_local_dt

_IMMUTABLE_CAP_FIELDS: frozenset[str] = frozenset(
    {"daily_limit", "hard_max_stake_eur", "allowed_pair", "leg_order", "whole_euro_only"}
)

# DRY-RUN transient browser-driver loss (exec-broker error code `driver_connection_lost`).
# Counted durably in the append-only `pilot_config_events` so the cooldown and the
# repeat-offender HALT survive a restart. The exec-broker remains the authority on
# slot retirement; these constants only govern engine-side dispatch behaviour.
DRIVER_CONNECTION_LOST_CODE = "driver_connection_lost"
DRIVER_LOST_WINDOW_SEC = 3600.0
DRIVER_LOST_HALT_THRESHOLD = 3
DRIVER_LOST_COOLDOWN_SEC = 60.0
_ALLOWED_CONFIG_FIELDS: frozenset[str] = frozenset(
    {
        "mode",
        "live_enabled",
        "dry_run",
        "allow_unverified_pilot",
        "max_stake_eur",
        "acknowledge_halt",
        "acknowledge_reason",
        "auto_keepalive_enabled",
        "auto_relogin_enabled",
        "keepalive_interval_sec",
        "active_hours_enabled",
        "pilot_policy",
    }
)
_CONFIG_MODES: frozenset[str] = frozenset({PilotMode.OFF.value, PilotMode.DRY_RUN.value, PilotMode.LIVE.value})
_SECRET_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "token",
        "cookie",
        "cookies",
        "secret",
        "auth",
        "authorization",
        "api_key",
        "proxy_password",
        "active_hours_seed",
    }
)

_SESSION_SCHEMA = f"""(
    bookmaker TEXT PRIMARY KEY CHECK (bookmaker IN ({", ".join(map(repr, SESSION_BOOKMAKERS))})),
    status TEXT NOT NULL CHECK (status IN ('logged_in', 'logged_out', 'needs_attention', 'login_in_progress')),
    logged_in INTEGER NOT NULL CHECK (logged_in IN (0, 1)),
    needs_attention INTEGER NOT NULL CHECK (needs_attention IN (0, 1)),
    attention_reason TEXT,
    balance_minor INTEGER CHECK (balance_minor IS NULL OR balance_minor >= 0),
    currency TEXT NOT NULL CHECK (currency = 'EUR'),
    last_checked_at REAL,
    last_login_at REAL,
    login_active INTEGER NOT NULL CHECK (login_active IN (0, 1)),
    vnc_started_at REAL,
    vnc_bind TEXT,
    vnc_port INTEGER CHECK (vnc_port IS NULL OR (vnc_port BETWEEN 5900 AND 5999)),
    vnc_url TEXT,
    vnc_ssh_tunnel_cmd TEXT,
    vnc_idle_timeout_sec INTEGER CHECK (vnc_idle_timeout_sec IS NULL OR (vnc_idle_timeout_sec BETWEEN 30 AND 3600)),
    last_keepalive_at REAL,
    keepalive_status TEXT NOT NULL DEFAULT 'idle',
    keepalive_reason TEXT,
    auto_relogin_status TEXT NOT NULL DEFAULT 'idle',
    auto_relogin_reason TEXT,
    auto_relogin_attempted_at REAL,
    auto_relogin_cooldown_until REAL,
    manual_vnc_required INTEGER NOT NULL DEFAULT 0 CHECK (manual_vnc_required IN (0, 1)),
    auto_login_hold TEXT,
    detail TEXT NOT NULL,
    updated_at REAL NOT NULL
) STRICT"""

_PILOT_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS pilot_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        live_enabled INTEGER NOT NULL CHECK (live_enabled IN (0, 1)),
        dry_run INTEGER NOT NULL CHECK (dry_run IN (0, 1)),
        allow_unverified_pilot INTEGER NOT NULL CHECK (allow_unverified_pilot IN (0, 1)),
        max_stake_eur INTEGER NOT NULL CHECK (max_stake_eur BETWEEN 2 AND 15),
        daily_limit INTEGER NOT NULL CHECK (daily_limit = 3),
        halted INTEGER NOT NULL CHECK (halted IN (0, 1)),
        halted_code TEXT,
        halted_reason TEXT,
        halted_at REAL,
        halted_attempt_id TEXT,
        active_attempt_id TEXT,
        auto_keepalive_enabled INTEGER NOT NULL DEFAULT 1 CHECK (auto_keepalive_enabled IN (0, 1)),
        auto_relogin_enabled INTEGER NOT NULL DEFAULT 0 CHECK (auto_relogin_enabled IN (0, 1)),
        keepalive_interval_sec INTEGER NOT NULL DEFAULT 1200 CHECK (keepalive_interval_sec BETWEEN 300 AND 3600),
        active_hours_enabled INTEGER NOT NULL DEFAULT 1 CHECK (active_hours_enabled IN (0, 1)),
        active_hours_seed TEXT NOT NULL DEFAULT '',
        pilot_policy TEXT NOT NULL DEFAULT 'legacy_micro/v1' CHECK (pilot_policy IN ('legacy_micro/v1', 'pilot_policy/v2')),
        updated_at REAL NOT NULL
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_active_hours_schedule (
        service_day TEXT PRIMARY KEY CHECK (length(service_day) = 10),
        start_local TEXT NOT NULL,
        cutoff_local TEXT NOT NULL,
        cutoff_offset_min INTEGER NOT NULL CHECK (cutoff_offset_min BETWEEN 0 AND 120),
        cutoff_ts REAL NOT NULL,
        created_at REAL NOT NULL
    ) STRICT""",
    "CREATE TABLE IF NOT EXISTS pilot_sessions " + _SESSION_SCHEMA,
    """CREATE TABLE IF NOT EXISTS pilot_session_action (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        owner TEXT NOT NULL,
        started_at REAL NOT NULL
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_session_alert (
        id INTEGER PRIMARY KEY AUTOINCREMENT, bookmaker TEXT NOT NULL UNIQUE,
        reason TEXT NOT NULL, attempted INTEGER NOT NULL, halted INTEGER NOT NULL,
        tries INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL, delivered INTEGER NOT NULL DEFAULT 0
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_decisions(
        decision_id INTEGER PRIMARY KEY, episode_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
        mode TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL, config_hash TEXT NOT NULL,
        first_at REAL NOT NULL,last_at REAL NOT NULL,repeats INTEGER NOT NULL,
        match_name TEXT NOT NULL,market TEXT NOT NULL,books TEXT NOT NULL,legs TEXT NOT NULL,
        ledger_op_id TEXT, UNIQUE(episode_id,attempt_id,mode,status,reason,config_hash,legs)) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_revalidations(
        episode_id TEXT NOT NULL, requested_at REAL NOT NULL, generation INTEGER NOT NULL,
        status TEXT NOT NULL, reason TEXT, timings TEXT NOT NULL, legs TEXT NOT NULL,
        PRIMARY KEY(episode_id,requested_at,generation)) STRICT""",
    "CREATE INDEX IF NOT EXISTS pilot_revalidations_requested ON pilot_revalidations(requested_at)",
    "CREATE TABLE IF NOT EXISTS pilot_sync_epoch(id INTEGER PRIMARY KEY CHECK(id=1), cutoff REAL NOT NULL) STRICT",
    "CREATE TABLE IF NOT EXISTS pilot_routes(attempt_id TEXT PRIMARY KEY,proxy_revision TEXT NOT NULL) STRICT",
    'CREATE INDEX IF NOT EXISTS pilot_decisions_time ON pilot_decisions(last_at DESC)',
    'CREATE INDEX IF NOT EXISTS pilot_decisions_attempt ON pilot_decisions(attempt_id)',
    'CREATE TABLE IF NOT EXISTS pilot_history_errors(id INTEGER PRIMARY KEY, errors INTEGER NOT NULL) STRICT',
    """CREATE TABLE IF NOT EXISTS pilot_policy(id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_positions(attempt_id TEXT PRIMARY KEY, record TEXT NOT NULL) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_attempts (
        attempt_id TEXT PRIMARY KEY CHECK (length(attempt_id) > 0),
        execution_id TEXT NOT NULL UNIQUE CHECK (length(execution_id) > 0),
        mode TEXT NOT NULL CHECK (mode IN ('LIVE', 'DRY_RUN')),
        status TEXT NOT NULL CHECK (status IN (
            'IN_PROGRESS', 'DRY_RUN_COMPLETE', 'HEDGED', 'STORNO_CONFIRMED',
            'ABORTED', 'MANUAL_INTERVENTION_REQUIRED', 'FAILED'
        )),
        execution_state TEXT,
        started_at REAL NOT NULL,
        finished_at REAL,
        bratislava_date TEXT NOT NULL CHECK (length(bratislava_date) = 10),
        match_name TEXT NOT NULL,
        sport TEXT NOT NULL,
        market TEXT NOT NULL,
        leg1_bookmaker TEXT NOT NULL,
        leg2_bookmaker TEXT NOT NULL CHECK (
            (mode = 'LIVE' AND leg1_bookmaker IN ('FortunaSK','NikeSK','Tipos','TipsportSK','MonacoBetSK')
             AND leg2_bookmaker IN ('FortunaSK','NikeSK','Tipos','TipsportSK','MonacoBetSK','Synottip')
             AND leg1_bookmaker <> leg2_bookmaker) OR
            (
                mode = 'DRY_RUN'
                AND leg1_bookmaker IN ('FortunaSK', 'NikeSK', 'Tipos', 'TipsportSK', 'Synottip', 'Stake', 'MonacoBetSK')
                AND leg2_bookmaker IN ('FortunaSK', 'NikeSK', 'Tipos', 'TipsportSK', 'Synottip', 'Stake', 'MonacoBetSK')
                AND leg1_bookmaker <> leg2_bookmaker
            )
        ),
        leg1_ticket_id TEXT,
        leg2_ticket_id TEXT,
        leg1_bt_op_id TEXT,
        leg1_bt_ticket_id TEXT,
        leg1_stake_cents INTEGER CHECK (leg1_stake_cents IS NULL OR leg1_stake_cents >= 0),
        leg2_stake_cents INTEGER CHECK (leg2_stake_cents IS NULL OR leg2_stake_cents >= 0),
        total_stake_cents INTEGER CHECK (total_stake_cents IS NULL OR total_stake_cents >= 0),
        guaranteed_net_cents INTEGER,
        unverified_pilot_override INTEGER NOT NULL CHECK (unverified_pilot_override IN (0, 1)),
        anomaly_code TEXT NOT NULL,
        halt_triggered INTEGER NOT NULL CHECK (halt_triggered IN (0, 1)),
        counts_toward_daily_cap INTEGER NOT NULL CHECK (counts_toward_daily_cap IN (0, 1)),
        reason TEXT NOT NULL,
        audit_dir TEXT,
        meta_json TEXT NOT NULL CHECK (json_valid(meta_json))
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_submit_intents (
        attempt_id TEXT NOT NULL REFERENCES pilot_attempts(attempt_id),
        phase TEXT NOT NULL CHECK(phase IN ('LEG1','LEG2')),
        opportunity_hash TEXT NOT NULL CHECK(length(opportunity_hash)=64),
        intent_id TEXT NOT NULL UNIQUE CHECK(length(intent_id)>0),
        bookmaker TEXT NOT NULL CHECK(bookmaker IN ('FortunaSK','NikeSK','Tipos','TipsportSK','Synottip','MonacoBetSK')),
        cents INTEGER NOT NULL CHECK(cents>0), submitted_at REAL NOT NULL,
        observed_cents INTEGER CHECK(observed_cents>0),
        outcome TEXT CHECK(outcome IN ('ACCEPTED','REJECTED','PARTIAL_ACCEPT','AMBIGUOUS_SUBMIT')),
        PRIMARY KEY(attempt_id,phase), UNIQUE(opportunity_hash,phase)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_config_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL CHECK (length(event_type) > 0),
        recorded_at REAL NOT NULL,
        details_json TEXT NOT NULL CHECK (json_valid(details_json))
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS pilot_skip_receipts (
        episode_tag TEXT NOT NULL, opportunity_key TEXT NOT NULL, episode_since REAL,
        mode TEXT NOT NULL, reason_code TEXT NOT NULL, first_at REAL NOT NULL, last_at REAL NOT NULL,
        detail TEXT NOT NULL, PRIMARY KEY (episode_tag, mode, reason_code)
    ) STRICT, WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS pilot_skips (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        skipped_at REAL NOT NULL,
        opportunity_key TEXT NOT NULL,
        match_name TEXT NOT NULL,
        sport TEXT NOT NULL,
        market TEXT NOT NULL,
        roi_pct REAL,
        mode TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        reason_label_sk TEXT NOT NULL,
        detail TEXT NOT NULL
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS idx_pilot_attempts_started ON pilot_attempts(started_at, mode, counts_toward_daily_cap)",
    "CREATE INDEX IF NOT EXISTS idx_pilot_attempts_status ON pilot_attempts(status)",
    "CREATE INDEX IF NOT EXISTS idx_pilot_skips_at ON pilot_skips(skipped_at DESC, seq DESC)",
    """CREATE TRIGGER IF NOT EXISTS pilot_config_events_no_update
       BEFORE UPDATE ON pilot_config_events
       BEGIN SELECT RAISE(ABORT, 'pilot_config_events is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS pilot_config_events_no_delete
       BEFORE DELETE ON pilot_config_events
       BEGIN SELECT RAISE(ABORT, 'pilot_config_events is append-only'); END""",
)


@dataclass(frozen=True)
class PilotConfigState:
    """Immutable snapshot of persisted ``pilot_config`` row."""

    live_enabled: bool
    dry_run: bool
    allow_unverified_pilot: bool
    max_stake_eur: int
    daily_limit: int
    halted: bool
    halted_code: str | None
    halted_reason: str | None
    halted_at: float | None
    halted_attempt_id: str | None
    active_attempt_id: str | None
    updated_at: float
    auto_keepalive_enabled: bool = True
    auto_relogin_enabled: bool = False
    keepalive_interval_sec: int = PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC
    active_hours_enabled: bool = True
    pilot_policy: str = PILOT_POLICY_LEGACY


def _ensure_private_path(db_path: Path) -> None:
    """Enforce non-symlink private 0700 parent directory and non-symlink DB file."""
    parent = db_path.parent
    if parent.is_symlink():
        raise PilotUnavailableError("unavailable", "Pilot store parent directory must not be a symlink")
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise PilotUnavailableError("unavailable", "Pilot store parent directory must not be a symlink")
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    if db_path.exists() and db_path.is_symlink():
        raise PilotUnavailableError("unavailable", "Pilot store DB path must not be a symlink")


def _chmod_private_file(path: Path) -> None:
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode):
            os.chmod(path, 0o600)
    except OSError:
        pass


def _chmod_private_db_files(db_path: Path) -> None:
    _chmod_private_file(db_path)
    _chmod_private_file(Path(f"{db_path}-wal"))
    _chmod_private_file(Path(f"{db_path}-shm"))


def _is_printable_text(value: str, max_len: int = 256) -> bool:
    if len(value) > max_len:
        return False
    return all(ord(ch) >= 32 and ord(ch) != 127 for ch in value)


_REVALIDATION_LIMIT = 100_000
_REVALIDATION_PRUNE_INTERVAL = 256
_REVALIDATION_TTL = 30 * 86400


# A grant is useful only to the open store that verified the observation.
# The counter survives DELETE/REPLACE and includes even byte-identical UPDATEs.
_SYNC_SCHEMA = {
    "pilot_sync_evidence_v1": """CREATE TABLE pilot_sync_evidence_v1(
        bookmaker TEXT PRIMARY KEY, rev INTEGER NOT NULL CHECK(rev >= 0),
        grant_rev INTEGER CHECK(grant_rev > 0 AND grant_rev <= rev)) STRICT""",
    **{
        f"pilot_sync_v1_{op}": f"""CREATE TRIGGER pilot_sync_v1_{op} AFTER {op} ON pilot_sessions
        BEGIN
            UPDATE pilot_sync_evidence_v1 SET rev=rev+1, grant_rev=NULL WHERE {books};
            SELECT CASE WHEN changes() <> {expected} THEN RAISE(ABORT,'invalid sync revision') END;
        END"""
        for op, books, expected in (
            ("insert", "bookmaker=NEW.bookmaker", "1"),
            ("delete", "bookmaker=OLD.bookmaker", "1"),
            ("update", "bookmaker IN (NEW.bookmaker,OLD.bookmaker)", "(1+(NEW.bookmaker<>OLD.bookmaker))"),
        )
    },
}


# Install as a unit in the existing WAL migration transaction. Keep the legacy
# attempt/intent rows, including their column order and historical counters.
# A missing subset must never look like a fresh, unused authorization.
_FINANCE_TABLES = {
    "reservations": """(
        reservation_id TEXT PRIMARY KEY REFERENCES pilot_attempts(attempt_id),
        approval_id TEXT NOT NULL UNIQUE CHECK(length(approval_id)>0),
        one_shot_token_digest TEXT NOT NULL UNIQUE CHECK(length(one_shot_token_digest)=64
            AND one_shot_token_digest NOT GLOB '*[^a-f0-9]*'),
        reserved_at REAL NOT NULL CHECK(reserved_at>0),
        binding TEXT NOT NULL CHECK(length(binding)=64)) STRICT""",
    "incidents": """(
        reservation_id TEXT NOT NULL REFERENCES pilot_attempts(attempt_id),
        intent_id TEXT NOT NULL REFERENCES pilot_submit_intents(intent_id),
        leg INTEGER NOT NULL CHECK(leg IN (1,2)),
        approved_cents INTEGER NOT NULL CHECK(approved_cents>0),
        accepted_cents INTEGER NOT NULL CHECK(accepted_cents>approved_cents),
        exposure_upper_cents INTEGER CHECK(exposure_upper_cents>=accepted_cents),
        observed_at REAL NOT NULL CHECK(observed_at>0),
        PRIMARY KEY(intent_id,accepted_cents)) STRICT""",
    # Keep the original incident immutable. A second source can increase its
    # upper bound or invalidate it without changing the amount actually booked.
    "incident_bounds": """(
        intent_id TEXT NOT NULL,
        accepted_cents INTEGER NOT NULL,
        exposure_upper_cents INTEGER CHECK(exposure_upper_cents>=accepted_cents),
        observed_at REAL NOT NULL CHECK(observed_at>0),
        FOREIGN KEY(intent_id,accepted_cents) REFERENCES pilot_finance_v1_incidents(intent_id,accepted_cents),
        UNIQUE(intent_id,accepted_cents,exposure_upper_cents)) STRICT""",
    "crashes": """(
        generation INTEGER PRIMARY KEY AUTOINCREMENT,
        reservation_id TEXT NOT NULL UNIQUE REFERENCES pilot_attempts(attempt_id),
        opened_at REAL NOT NULL CHECK(opened_at>0)) STRICT""",
    "resolutions": """(
        generation INTEGER PRIMARY KEY REFERENCES pilot_finance_v1_crashes(generation),
        resolved_at REAL NOT NULL CHECK(resolved_at>0),
        journal_seq INTEGER NOT NULL CHECK(journal_seq>0),
        ledger_seq INTEGER NOT NULL CHECK(ledger_seq>=0)) STRICT""",
}
# One immutable row per repeatable attempt. The checks repeat PILOT_V2_LIMITS
# on purpose: a faulty caller cannot store a larger authorization.
_PILOT_V2_TABLE = f"""(
        reservation_id TEXT PRIMARY KEY REFERENCES pilot_attempts(attempt_id),
        opportunity_hash TEXT NOT NULL CHECK(length(opportunity_hash)=64),
        leg1_cents INTEGER NOT NULL CHECK(leg1_cents BETWEEN 100 AND 2400 AND leg1_cents%100=0),
        leg2_cents INTEGER NOT NULL CHECK(leg2_cents BETWEEN 100 AND 2400 AND leg2_cents%100=0),
        cost_cents INTEGER NOT NULL CHECK(cost_cents>=0),
        reserved_at REAL NOT NULL CHECK(reserved_at>0),
        expires_at REAL NOT NULL CHECK(expires_at>reserved_at),
        binding TEXT NOT NULL UNIQUE CHECK(length(binding)=64),
        policy TEXT NOT NULL CHECK(policy='{PILOT_POLICY_V2}'),
        authorization TEXT NOT NULL CHECK(json_valid(authorization)),
        CHECK(leg1_cents+leg2_cents+cost_cents<=2500)) STRICT"""
_FINANCE_SCHEMA = {
    f"pilot_finance_v1_{name}": f"CREATE TABLE pilot_finance_v1_{name}{ddl}"
    for name, ddl in _FINANCE_TABLES.items()
}
_FINANCE_SCHEMA["pilot_finance_v2_reservations"] = f"CREATE TABLE pilot_finance_v2_reservations{_PILOT_V2_TABLE}"
_FINANCE_SCHEMA.update({
    f"{table}_no_{op}": f"""CREATE TRIGGER {table}_no_{op} BEFORE {op} ON {table}
        BEGIN SELECT RAISE(ABORT,'immutable financial evidence'); END"""
    for table in tuple(_FINANCE_SCHEMA) for op in ("update", "delete")
})
_FINANCE_SCHEMA["pilot_finance_v2_reservations_live_only"] = """CREATE TRIGGER pilot_finance_v2_reservations_live_only
    BEFORE INSERT ON pilot_finance_v2_reservations
    WHEN NOT EXISTS (SELECT 1 FROM pilot_attempts WHERE attempt_id=NEW.reservation_id AND mode='LIVE')
    BEGIN SELECT RAISE(ABORT,'rehearsal cannot be authorized'); END"""
_FINANCE_V1 = {name: ddl for name, ddl in _FINANCE_SCHEMA.items() if name.startswith("pilot_finance_v1_")}
_FINANCE_BEFORE_BOUNDS = {name: ddl for name, ddl in _FINANCE_V1.items()
                          if not name.startswith("pilot_finance_v1_incident_bounds")}
_INCIDENT_HISTORY = """SELECT * FROM pilot_finance_v1_incidents
    UNION ALL
    SELECT i.reservation_id,i.intent_id,i.leg,i.approved_cents,i.accepted_cents,
           b.exposure_upper_cents,b.observed_at
    FROM pilot_finance_v1_incident_bounds b
    JOIN pilot_finance_v1_incidents i USING(intent_id,accepted_cents)"""


@dataclass(frozen=True, slots=True, repr=False)
class OneShotReservation:
    reservation_id: str
    approval_id: str
    one_shot_token_digest: str
    reserved_at: float
    schema: str = field(default="one_shot_reservation/v1", init=False)


@dataclass(frozen=True, slots=True, repr=False)
class PilotReservation:
    reservation_id: str
    binding: str
    stakes_cents: tuple[int, int]
    cost_cents: int
    reserved_at: float
    expires_at: float
    schema: str = field(default="pilot_reservation/v2", init=False)


@dataclass(frozen=True, slots=True, repr=False)
class CrashBarrier:
    generation: int
    reservation_id: str
    opened_at: float
    resolved_at: float | None
    schema: str = field(default="crash_barrier/v1", init=False)


@dataclass(frozen=True, slots=True, repr=False)
class OverfillIncident:
    reservation_id: str
    intent_id: str
    leg: int
    approved_cents: int
    accepted_cents: int
    exposure_upper_cents: int | None
    observed_at: float
    schema: str = field(default="overfill_incident/v1", init=False)


@dataclass(repr=False, slots=True)
class _SyncRead:
    book: str
    revision: int
    previous: int | None
    verified: tuple[float, int] | None = None
    clean_skip: bool = False
    login_reserved: bool = False


@dataclass(frozen=True, repr=False, slots=True)
class SyncProof:
    store: PilotStore
    book: str
    owner: str
    grant: int
    observed_after: float


class PilotStore:
    """SQLite WAL durable state store for R21 micro-pilot configuration, sessions, halts, and daily cap."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        reset_live_on_boot: bool = True,
        max_session_age_sec: float = 900.0,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._is_memory = self.db_path == ":memory:" or self.db_path.startswith("file::memory:")
        self.max_session_age_sec = float(max_session_age_sec)
        if (
            isinstance(max_session_age_sec, bool)
            or not math.isfinite(self.max_session_age_sec)
            or self.max_session_age_sec <= 0
        ):
            raise ValueError("max_session_age_sec must be finite and positive")
        self._env = env
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._memory_session_io = threading.Lock()
        self._session_io_owner: int | None = None
        self._sync_pid = os.getpid()
        self._sync_grants: dict[str, int] = {}
        self._sync_pending: _SyncRead | None = None
        self._revalidation_writes = 0

        if not self._is_memory:
            _ensure_private_path(Path(self.db_path))
            self._session_lock_path = Path(self.db_path + ".session-action.lock").absolute()

        self._conn = sqlite3.connect(
            self.db_path,
            isolation_level=None,
            timeout=15.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._init_db(reset_live_on_boot=reset_live_on_boot)
        except BaseException:
            self.close()
            raise

        if not self._is_memory:
            _chmod_private_db_files(Path(self.db_path))

    def _now(self, now_ts: float | None = None) -> float:
        return require_finite_ts(self._clock() if now_ts is None else now_ts, "now_ts")

    def _init_db(self, *, reset_live_on_boot: bool) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 15000")
            if not self._is_memory:
                mode = str(self._conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
                if mode != "wal":
                    raise PilotUnavailableError("unavailable", f"Expected SQLite WAL mode, got {mode!r}")
                self._conn.execute("PRAGMA synchronous = FULL")
                sync_val = int(self._conn.execute("PRAGMA synchronous").fetchone()[0])
                if sync_val < 2:
                    raise PilotUnavailableError("unavailable", f"Expected synchronous >= FULL, got {sync_val!r}")

            now = self._now()
            # SQLite cannot drop a referenced parent with foreign_keys ON. Validate before COMMIT.
            self._conn.execute("PRAGMA foreign_keys=OFF")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                # Rebuild original NikeSK-only or R26 Tipos-only pilot_attempts schema inside this tx.
                prior = self._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='pilot_attempts'"
                ).fetchone()
                if prior and (
                    "leg1_bookmaker = 'FortunaSK' AND leg2_bookmaker = 'NikeSK'" in prior[0] or
                    "CHECK (leg2_bookmaker = 'NikeSK')" in prior[0]
                    or "AND leg2_bookmaker = 'Tipos'" in prior[0]
                ):
                    ddl = next(s for s in _PILOT_DDL if s.startswith("CREATE TABLE IF NOT EXISTS pilot_attempts "))
                    self._conn.execute(ddl.replace("IF NOT EXISTS pilot_attempts", "pilot_attempts_new"))
                    canonical_att = {
                        str(r["name"]).lower()
                        for r in self._conn.execute("PRAGMA table_info(pilot_attempts_new)").fetchall()
                    }
                    att_names: list[str] = []
                    for col in self._conn.execute("PRAGMA table_info(pilot_attempts)").fetchall():
                        name = '"' + str(col["name"]).replace('"', '""') + '"'
                        att_names.append(name)
                        if str(col["name"]).lower() in canonical_att:
                            continue
                        kind = str(col["type"]).upper()
                        if kind not in {"INT", "INTEGER", "REAL", "TEXT", "BLOB", "ANY"}:
                            raise PilotUnavailableError("unavailable", "Unsupported pilot_attempts column type")
                        definition = f"{name} {kind}"
                        if col["notnull"]:
                            definition += " NOT NULL"
                        if col["dflt_value"] is not None:
                            definition += f" DEFAULT ({col['dflt_value']})"
                        self._conn.execute(f"ALTER TABLE pilot_attempts_new ADD COLUMN {definition}")
                    att_col_list = ", ".join(att_names)
                    self._conn.execute(
                        f"INSERT INTO pilot_attempts_new ({att_col_list}) SELECT {att_col_list} FROM pilot_attempts"
                    )
                    self._conn.execute("DROP TABLE pilot_attempts")
                    self._conn.execute("ALTER TABLE pilot_attempts_new RENAME TO pilot_attempts")
                for stmt in _PILOT_DDL:
                    self._conn.execute(stmt)

                # Forward-compatible migration for existing pilot_config tables missing R22 session resilience columns
                cfg_cols = {
                    str(r["name"])
                    for r in self._conn.execute("PRAGMA table_info(pilot_config)").fetchall()
                }
                for col_name, col_ddl in (
                    ("auto_keepalive_enabled", "INTEGER NOT NULL DEFAULT 1"),
                    ("auto_relogin_enabled", "INTEGER NOT NULL DEFAULT 0"),
                    ("keepalive_interval_sec", f"INTEGER NOT NULL DEFAULT {PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC}"),
                    ("active_hours_enabled", "INTEGER NOT NULL DEFAULT 1"),
                    ("active_hours_seed", "TEXT NOT NULL DEFAULT ''"),
                    ("pilot_policy", "TEXT NOT NULL DEFAULT 'legacy_micro/v1' "
                                     "CHECK (pilot_policy IN ('legacy_micro/v1', 'pilot_policy/v2'))"),
                ):
                    if col_name not in cfg_cols:
                        self._conn.execute(f"ALTER TABLE pilot_config ADD COLUMN {col_name} {col_ddl}")

                # Forward-compatible migration for existing pilot_sessions tables missing VNC / R22 keepalive columns
                sess_cols = {
                    str(r["name"])
                    for r in self._conn.execute("PRAGMA table_info(pilot_sessions)").fetchall()
                }
                for col_name, col_ddl in (
                    ("vnc_bind", "TEXT"),
                    ("vnc_port", "INTEGER"),
                    ("vnc_url", "TEXT"),
                    ("vnc_ssh_tunnel_cmd", "TEXT"),
                    ("vnc_idle_timeout_sec", "INTEGER"),
                    ("last_keepalive_at", "REAL"),
                    ("keepalive_status", "TEXT NOT NULL DEFAULT 'idle'"),
                    ("keepalive_reason", "TEXT"),
                    ("auto_relogin_status", "TEXT NOT NULL DEFAULT 'idle'"),
                    ("auto_relogin_reason", "TEXT"),
                    ("auto_relogin_attempted_at", "REAL"),
                    ("auto_relogin_cooldown_until", "REAL"),
                    ("manual_vnc_required", "INTEGER NOT NULL DEFAULT 0"),
                    ("auto_login_hold", "TEXT"),
                ):
                    if col_name not in sess_cols:
                        self._conn.execute(f"ALTER TABLE pilot_sessions ADD COLUMN {col_name} {col_ddl}")

                # Widen the session CHECK without changing the execution allowlists.
                # SQLite cannot ALTER a CHECK: rebuild table inside this BEGIN IMMEDIATE tx.
                sess_sql = str(
                    self._conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='pilot_sessions'"
                    ).fetchone()["sql"]
                )
                allowed = re.search(r"\bbookmaker\s+IN\s*\(([^)]*)\)", sess_sql, re.IGNORECASE)
                if not allowed or any(f"'{bm}'" not in allowed[1] for bm in SESSION_BOOKMAKERS):
                    # Check before DROP TABLE destroys the evidence triggers. Never
                    # repair an already incomplete schema during registry growth.
                    had_evidence = self._has_sync_evidence_tx()
                    self._conn.execute("PRAGMA defer_foreign_keys = ON")
                    self._conn.execute("CREATE TABLE pilot_sessions_new " + _SESSION_SCHEMA)
                    canonical = {r["name"] for r in self._conn.execute("PRAGMA table_info(pilot_sessions_new)")}
                    names = []
                    for col in self._conn.execute("PRAGMA table_info(pilot_sessions)").fetchall():
                        name = '"' + col["name"].replace('"', '""') + '"'
                        names.append(name)
                        if col["name"].lower() in canonical:
                            continue
                        kind = col["type"].upper()
                        if kind not in {"INT", "INTEGER", "REAL", "TEXT", "BLOB", "ANY"}:
                            raise PilotUnavailableError("unavailable", "Unsupported pilot_sessions column type")
                        definition = f"{name} {kind}"
                        if col["notnull"]:
                            definition += " NOT NULL"
                        if col["dflt_value"] is not None:
                            definition += f" DEFAULT ({col['dflt_value']})"
                        self._conn.execute(f"ALTER TABLE pilot_sessions_new ADD COLUMN {definition}")
                    col_list = ", ".join(names)
                    self._conn.execute(f"INSERT INTO pilot_sessions_new ({col_list}) SELECT {col_list} FROM pilot_sessions")
                    self._conn.execute("DROP TABLE pilot_sessions")
                    self._conn.execute("ALTER TABLE pilot_sessions_new RENAME TO pilot_sessions")
                    if had_evidence:
                        # The copy bypassed the triggers: revoke prior grants while
                        # retaining monotonic revisions, then guard the new table.
                        self._conn.execute("UPDATE pilot_sync_evidence_v1 SET rev=rev+1, grant_rev=NULL")
                        for ddl in _SYNC_SCHEMA.values():
                            if ddl.startswith("CREATE TRIGGER "):
                                self._conn.execute(ddl)

                initial = live.default_policy()
                if self._conn.execute("SELECT 1 FROM sqlite_master WHERE name='pilot_exposure_limits'").fetchone():
                    for scope, cents in self._conn.execute('SELECT scope,cents FROM pilot_exposure_limits'):
                        if scope == 'GLOBAL' and cents != 4500:
                            initial['global_eur'] = cents // 100
                        elif scope != 'GLOBAL' and cents != 4200:
                            initial['books'][scope]['exposure_eur'] = cents // 100
                    self._conn.execute('DROP TABLE pilot_exposure_limits')
                self._conn.execute('INSERT OR IGNORE INTO pilot_policy VALUES(1,?)', (json.dumps(initial),))
                # Older broker versions supplied EUR and timestamps even when the observation lacked them.
                self._conn.execute('INSERT OR IGNORE INTO pilot_sync_epoch VALUES(1,?)', (now,))
                self.sync_epoch = self._conn.execute('SELECT cutoff FROM pilot_sync_epoch').fetchone()[0]
                cfg_row = self._conn.execute("SELECT * FROM pilot_config WHERE id = 1").fetchone()
                if cfg_row is None:
                    ah_seed = secrets.token_hex(16)
                    self._conn.execute(
                        "INSERT INTO pilot_config("
                        "id, live_enabled, dry_run, allow_unverified_pilot, max_stake_eur, daily_limit, "
                        "halted, halted_code, halted_reason, halted_at, halted_attempt_id, active_attempt_id, "
                        "auto_keepalive_enabled, auto_relogin_enabled, keepalive_interval_sec, "
                        "active_hours_enabled, active_hours_seed, updated_at"
                        ") VALUES (1, 0, 0, 0, ?, ?, 0, NULL, NULL, NULL, NULL, NULL, 1, 0, ?, 1, ?, ?)",
                        (
                            PILOT_HARD_MAX_STAKE_EUR,
                            PILOT_HARD_DAILY_LIMIT,
                            PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC,
                            ah_seed,
                            now,
                        ),
                    )
                    self._append_event_tx("store_initialized", now, {"max_stake_eur": PILOT_HARD_MAX_STAKE_EUR})
                else:
                    if not str(cfg_row["active_hours_seed"] or "").strip():
                        self._conn.execute(
                            "UPDATE pilot_config SET active_hours_seed = ? WHERE id = 1",
                            (secrets.token_hex(16),),
                        )
                    if reset_live_on_boot and int(cfg_row["live_enabled"]) != 0:
                        # R21 Lock #4: ALWAYS force live_enabled=False on fresh boot/init!
                        self._conn.execute(
                            "UPDATE pilot_config SET live_enabled = 0, updated_at = ? WHERE id = 1",
                            (now,),
                        )
                        self._append_event_tx("boot_live_reset", now, {"previous_live_enabled": True})

                self._ensure_active_hours_schedule_tx(now)

                self._init_finance_tx()
                self._init_sync_evidence_tx()
                for bm in SESSION_BOOKMAKERS:
                    existing = self._conn.execute(
                        "SELECT 1 FROM pilot_sessions WHERE bookmaker = ?", (bm,)
                    ).fetchone()
                    if existing is None:
                        self._conn.execute(
                            "INSERT INTO pilot_sessions("
                            "bookmaker, status, logged_in, needs_attention, attention_reason, "
                            "balance_minor, currency, last_checked_at, last_login_at, login_active, "
                            "vnc_started_at, detail, updated_at"
                            ") VALUES (?, 'logged_out', 0, 0, NULL, NULL, 'EUR', NULL, NULL, 0, NULL, '', ?)",
                            (bm, now),
                        )

                # Rows written before the hold existed, or by an older release after a rollback.
                for bm in SESSION_BOOKMAKERS:
                    self._update_login_hold_tx(self._read_session_tx(bm))

                if self._conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise PilotUnavailableError("unavailable", "Pilot foreign key mismatch")
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            finally:
                self._conn.execute("PRAGMA foreign_keys=ON")

    def _init_finance_tx(self) -> None:
        db = self._conn
        existing = dict(db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE name GLOB 'pilot_finance_*'"))
        if existing and existing not in (_FINANCE_BEFORE_BOUNDS, _FINANCE_V1, _FINANCE_SCHEMA):
            raise PilotUnavailableError("schema_invalid", "Unexpected financial evidence schema")
        for name, ddl in _FINANCE_SCHEMA.items():
            if name not in existing:
                db.execute(ddl)
        for event, table in (("one_shot_consumed", "pilot_finance_v1_reservations"),
                             ("pilot_v2_reserved", "pilot_finance_v2_reservations"),
                             ("external_overfill", f"({_INCIDENT_HISTORY})"),
                             ("crash_reconciled", "pilot_finance_v1_resolutions")):
            if db.execute(f"SELECT (SELECT COUNT(*) FROM pilot_config_events WHERE event_type=?) "
                          f"<> (SELECT COUNT(*) FROM {table})", (event,)).fetchone()[0]:
                raise PilotUnavailableError("schema_invalid", "Incomplete financial evidence")
        # Also import negative evidence from an older writer after rollback.
        # No historic attempt is given a grant or deemed reconciled.
        db.execute("""INSERT INTO pilot_finance_v1_crashes(reservation_id,opened_at)
            SELECT attempt_id,MAX(started_at,COALESCE(finished_at,started_at)) FROM pilot_attempts
            WHERE mode='LIVE' AND anomaly_code='crash_recovery_uncertain'
            AND NOT EXISTS (SELECT 1 FROM pilot_finance_v1_crashes WHERE reservation_id=attempt_id)
            ORDER BY started_at,attempt_id""")
        for claim in db.execute("""SELECT * FROM pilot_submit_intents i WHERE observed_cents>cents
                AND NOT EXISTS (SELECT 1 FROM pilot_finance_v1_incidents f
                    WHERE f.intent_id=i.intent_id AND f.accepted_cents=i.observed_cents)""").fetchall():
            self._incident_tx(claim, claim["observed_cents"], claim["submitted_at"])

    def _has_sync_evidence_tx(self) -> bool:
        """Only a legacy database may lack the entire evidence schema."""
        db = self._conn
        existing = dict(db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE name GLOB 'pilot_sync_evidence_v*' "
            "OR name GLOB 'pilot_sync_v*_*'"
        ))
        if not existing:
            return False
        if existing != _SYNC_SCHEMA or db.execute(
                "SELECT 1 FROM pilot_sessions s LEFT JOIN pilot_sync_evidence_v1 e USING(bookmaker) "
                "WHERE e.bookmaker IS NULL LIMIT 1").fetchone():
            raise PilotUnavailableError("unavailable", "Unexpected session evidence schema")
        return True

    def _init_sync_evidence_tx(self) -> None:
        db = self._conn
        if not self._has_sync_evidence_tx():
            for ddl in _SYNC_SCHEMA.values():
                db.execute(ddl)
        db.executemany("INSERT OR IGNORE INTO pilot_sync_evidence_v1 VALUES (?,0,NULL)",
                       ((book,) for book in SESSION_BOOKMAKERS))
        self._sync_schema_version = db.execute("PRAGMA main.schema_version").fetchone()[0]

    def _sync_state_tx(self, book: str) -> tuple[int, int | None]:
        db = self._conn
        if (os.getpid() != self._sync_pid
                or db.execute("PRAGMA main.schema_version").fetchone()[0] != self._sync_schema_version):
            self._sync_grants.clear()
            raise PilotUnavailableError("unavailable", "Session evidence changed; reopen required")
        row = db.execute("SELECT rev,grant_rev FROM pilot_sync_evidence_v1 WHERE bookmaker=?", (book,)).fetchone()
        if row is None:
            raise PilotUnavailableError("unavailable", "Missing session evidence")
        return row[0], row[1]

    @contextmanager
    def _sync_transaction(self, *, guard: bool = False):
        """Only release our own transaction, including on an interrupted BEGIN/COMMIT."""
        with self._lock:
            db = self._conn
            if db is None or db.in_transaction or os.getpid() != self._sync_pid:
                raise PilotUnavailableError("unavailable", "Independent session transaction required")
            timeout = db.execute("PRAGMA busy_timeout").fetchone()[0] if guard else None
            try:
                if guard:
                    # Do not wait on a pilot writer while holding the journal writer.
                    db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
                yield
                if not guard:
                    db.execute("COMMIT")
            finally:
                try:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    if timeout is not None:
                        db.execute(f"PRAGMA busy_timeout={int(timeout)}")
                except BaseException:
                    self.close()
                    raise

    def begin_sync_read(self, bookmaker: str, *, login_reserved: bool = False) -> _SyncRead:
        """Revoke before dispatch. A failed or interrupted read needs no cleanup write."""
        book = validate_session_bookmaker(bookmaker)
        if login_reserved:
            # The existing login reservation already revoked via the session trigger.
            # Never introduce another fallible write between reservation and dispatch.
            read = self._sync_pending
            if self.session_io_owned() and read and read.book == book and read.login_reserved:
                read.login_reserved = False
                return read
            return _SyncRead(book, -1, None)
        with self._sync_transaction():
            rev, prior = self._sync_state_tx(book)
            self._conn.execute("UPDATE pilot_sync_evidence_v1 SET rev=rev+1,grant_rev=NULL WHERE bookmaker=?",
                               (book,))
            if self._sync_state_tx(book) != (rev + 1, None):
                raise PilotUnavailableError("unavailable", "Session read not reserved")
            read = _SyncRead(book, rev + 1, prior)
        if self.session_io_owned():
            self._sync_pending = read
        return read

    def _owns_read_tx(self, book: str, read: _SyncRead) -> bool:
        return (self.session_io_owned() and self._sync_pending is read and book == read.book
                and self._sync_state_tx(book) == (read.revision, None))

    def skip_sync_read(self, read: _SyncRead) -> None:
        """Only for a confirmed no-dispatch response without a diagnostic write."""
        with self._sync_transaction():
            if read.clean_skip and self._owns_read_tx(read.book, read):
                self._conn.execute("UPDATE pilot_sync_evidence_v1 SET rev=rev+1,grant_rev=? WHERE bookmaker=?",
                                   (read.previous, read.book))
                self._sync_pending = None

    def sync_proof(self, session: SessionHealthResult, owner: str, observed_after: float) -> SyncProof:
        """Cheap route precheck. Only sync_guard authorizes a journal write."""
        with self._lock:
            book = session.bookmaker
            grant = self._sync_grants.get(book)
            if (grant is None or not self.session_io_owned() or not owner
                    or not session.checked_at or type(observed_after) not in (int, float)
                    or not math.isfinite(observed_after) or not session.checked_at > observed_after
                    or self._sync_state_tx(book)[1] != grant):
                raise ValueError("invalid_session")
            return SyncProof(self, book, owner, grant, observed_after)

    @contextmanager
    def sync_guard(self, proof: SyncProof, session: SessionHealthResult):
        """Enter after Ledger.locked(write=True), release only after its transaction exits."""
        with self._sync_transaction(guard=True):
            cfg = self._read_config_tx()
            epoch = self._conn.execute("SELECT cutoff FROM pilot_sync_epoch WHERE id=1").fetchone()
            if (proof != self.sync_proof(session, proof.owner, proof.observed_after)
                    or not self._conn.execute("SELECT 1 FROM pilot_session_action WHERE id=1 AND owner=?",
                                              (proof.owner,)).fetchone()
                    or cfg.live_enabled or not cfg.dry_run or cfg.active_attempt_id is not None
                    or self.pending_submits() or epoch is None or epoch[0] != self.sync_epoch
                    or not session.checked_at > epoch[0] or session.auto_login_hold
                    or self._read_session_tx(proof.book) != session
                    or self._conn.execute("SELECT 1 FROM pilot_sessions WHERE login_active=1 "
                                          "OR status='login_in_progress' LIMIT 1").fetchone()):
                raise ValueError("invalid_session")
            yield

    def _append_event_tx(self, event_type: str, recorded_at: float, details: Mapping[str, Any]) -> None:
        clean = sanitize_pilot_payload(dict(details))
        self._conn.execute(
            "INSERT INTO pilot_config_events(event_type, recorded_at, details_json) VALUES (?, ?, ?)",
            (event_type, float(recorded_at), json.dumps(clean, ensure_ascii=False, sort_keys=True)),
        )

    @property
    def journal_mode(self) -> str:
        with self._lock:
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._sync_grants.clear()
            self._sync_pending = None
            if getattr(self, "_conn", None) is not None:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> PilotStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # State Reads
    # ------------------------------------------------------------------

    def _read_config_tx(self) -> PilotConfigState:
        row = self._conn.execute("SELECT * FROM pilot_config WHERE id = 1").fetchone()
        if row is None:
            raise PilotUnavailableError("unavailable", "pilot_config singleton row missing")
        return PilotConfigState(
            live_enabled=bool(row["live_enabled"]),
            dry_run=bool(row["dry_run"]),
            allow_unverified_pilot=bool(row["allow_unverified_pilot"]),
            max_stake_eur=int(row["max_stake_eur"]),
            daily_limit=int(row["daily_limit"]),
            halted=bool(row["halted"]),
            halted_code=row["halted_code"],
            halted_reason=row["halted_reason"],
            halted_at=row["halted_at"],
            halted_attempt_id=row["halted_attempt_id"],
            active_attempt_id=row["active_attempt_id"],
            updated_at=float(row["updated_at"]),
            auto_keepalive_enabled=bool(row["auto_keepalive_enabled"]),
            auto_relogin_enabled=bool(row["auto_relogin_enabled"]),
            keepalive_interval_sec=int(row["keepalive_interval_sec"]),
            active_hours_enabled=bool(row["active_hours_enabled"]),
            pilot_policy=row["pilot_policy"],
        )

    def _ensure_active_hours_schedule_tx(self, now_ts: float) -> sqlite3.Row:
        """Read or durably create the persisted active-hours window row for ``now_ts``'s service day."""
        sd = pilot_service_day(now_ts).isoformat()
        row = self._conn.execute(
            "SELECT service_day, start_local, cutoff_local, cutoff_offset_min, cutoff_ts, created_at "
            "FROM pilot_active_hours_schedule WHERE service_day = ?",
            (sd,),
        ).fetchone()
        if row is not None:
            return row

        opened_tx = False
        if not self._conn.in_transaction:
            self._conn.execute("BEGIN IMMEDIATE")
            opened_tx = True
        try:
            row = self._conn.execute(
                "SELECT service_day, start_local, cutoff_local, cutoff_offset_min, cutoff_ts, created_at "
                "FROM pilot_active_hours_schedule WHERE service_day = ?",
                (sd,),
            ).fetchone()
            if row is None:
                seed_row = self._conn.execute(
                    "SELECT active_hours_seed FROM pilot_config WHERE id = 1"
                ).fetchone()
                seed = str(seed_row["active_hours_seed"] or "").strip() if seed_row is not None else ""
                if not seed:
                    seed = secrets.token_hex(16)
                    self._conn.execute(
                        "UPDATE pilot_config SET active_hours_seed = ? WHERE id = 1",
                        (seed,),
                    )
                offset_min = compute_active_hours_offset(seed, sd)
                win = active_hours_window_for_service_day(sd, offset_min)
                self._conn.execute(
                    "INSERT OR IGNORE INTO pilot_active_hours_schedule("
                    "service_day, start_local, cutoff_local, cutoff_offset_min, cutoff_ts, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        win["service_day"],
                        win["start_local"],
                        win["cutoff_local"],
                        win["cutoff_offset_min"],
                        win["cutoff_ts"],
                        float(now_ts),
                    ),
                )
                row = self._conn.execute(
                    "SELECT service_day, start_local, cutoff_local, cutoff_offset_min, cutoff_ts, created_at "
                    "FROM pilot_active_hours_schedule WHERE service_day = ?",
                    (sd,),
                ).fetchone()
            if opened_tx:
                self._conn.execute("COMMIT")
        except BaseException:
            if opened_tx and self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        if row is None:
            raise PilotUnavailableError("unavailable", f"Failed to persist active-hours schedule for {sd}")
        return row

    def _active_hours_state_tx(self, cfg: PilotConfigState, now_ts: float) -> dict[str, Any]:
        row = self._ensure_active_hours_schedule_tx(now_ts)
        sd = str(row["service_day"])
        start_local = str(row["start_local"])
        cutoff_local = str(row["cutoff_local"])
        cutoff_offset_min = int(row["cutoff_offset_min"])
        cutoff_ts = float(row["cutoff_ts"])
        win = active_hours_window_for_service_day(sd, cutoff_offset_min)
        start_ts = float(win["start_ts"])
        next_open_ts = float(win["next_open_ts"])
        in_window = bool(start_ts <= now_ts < cutoff_ts)
        return {
            "enabled": cfg.pilot_policy == PILOT_POLICY_V2 or bool(cfg.active_hours_enabled),
            "timezone": PILOT_TIMEZONE,
            "service_day": sd,
            "start_local": start_local,
            "cutoff_local": cutoff_local,
            "cutoff_at": cutoff_ts,
            "in_window": in_window,
            "next_open_at": None if in_window else next_open_ts,
            "window_label": f"{start_local} – {cutoff_local}",
        }

    def get_active_hours_state(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Return the current persisted Europe/Bratislava owner availability window state."""
        with self._lock:
            now = self._now(now_ts)
            cfg = self._read_config_tx()
            return self._active_hours_state_tx(cfg, now)

    def get_config(self) -> PilotConfigState:
        with self._lock:
            return self._read_config_tx()

    def _read_session_tx(self, bookmaker: str) -> SessionHealthResult:
        bm = validate_session_bookmaker(bookmaker)
        row = self._conn.execute("SELECT * FROM pilot_sessions WHERE bookmaker = ?", (bm,)).fetchone()
        if row is None:
            raise PilotUnavailableError("unavailable", f"Missing session row for {bm}")
        status = PilotSessionStatus(row["status"])
        return SessionHealthResult(
            bookmaker=bm,
            status=status,
            logged_in=bool(row["logged_in"]),
            checked_at=row["last_checked_at"],
            balance_minor=row["balance_minor"],
            currency=row["currency"],
            needs_attention=bool(row["needs_attention"]),
            attention_reason=row["attention_reason"],
            last_login_at=row["last_login_at"],
            login_active=bool(row["login_active"]),
            vnc_started_at=row["vnc_started_at"],
            vnc_bind=row["vnc_bind"],
            vnc_port=row["vnc_port"],
            vnc_url=row["vnc_url"],
            vnc_ssh_tunnel_cmd=row["vnc_ssh_tunnel_cmd"],
            vnc_idle_timeout_sec=row["vnc_idle_timeout_sec"],
            detail=session_reason_code(row["detail"]) if row["detail"] else "",
            last_keepalive_at=row["last_keepalive_at"],
            keepalive_status=row["keepalive_status"] or "idle",
            keepalive_reason=row["keepalive_reason"],
            auto_relogin_status=row["auto_relogin_status"] or "idle",
            auto_relogin_reason=row["auto_relogin_reason"],
            auto_relogin_attempted_at=row["auto_relogin_attempted_at"],
            auto_relogin_cooldown_until=row["auto_relogin_cooldown_until"],
            manual_vnc_required=bool(row["manual_vnc_required"]),
            auto_login_hold=row["auto_login_hold"],
        )

    def _update_login_hold_tx(self, sess: SessionHealthResult, now: float | None = None) -> None:
        """Latch or lift the automatic login hold from a stored session row.

        A later check may replace ``attention_reason``, but only a proven login lifts the hold.
        Without ``now`` (startup backfill) the audit log stays as it was.
        """
        prev = sess.auto_login_hold
        if sess.logged_in and now is None:
            # A pre-crash success predates any still-open reservation.
            return
        if sess.logged_in:
            hold = None
        elif sess.detail == "logout":
            hold = "logout"
        elif prev == "logout":
            return
        elif sess.detail == "vnc_guest":
            hold = prev or "vnc_guest"
        elif (sess.needs_attention or sess.attention_reason) and not login_safe_reason(sess.attention_reason):
            hold = sess.attention_reason or "needs_attention"
            # An inconclusive read must never turn a prior denial into a retryable hold.
            if prev and (hold in STARTUP_RECONCILE_REASONS
                         or (prev not in READ_ONLY_HOLDS and hold in READ_ONLY_HOLDS)):
                return
        else:
            hold = prev
        if hold == prev:
            return
        self._conn.execute("UPDATE pilot_sessions SET auto_login_hold = ? WHERE bookmaker = ?", (hold, sess.bookmaker))
        if now is not None:
            self._append_event_tx("auto_login_hold", now, {"bookmaker": sess.bookmaker, "hold": hold, "previous": prev})

    def get_session(self, bookmaker: str) -> SessionHealthResult:
        with self._lock:
            return self._read_session_tx(bookmaker)

    def get_all_sessions(self) -> dict[str, SessionHealthResult]:
        with self._lock:
            return {bm: self._read_session_tx(bm) for bm in SESSION_BOOKMAKERS}

    def _today_counts_tx(self, now_ts: float) -> tuple[str, int, int, int]:
        """Return (today_date_sk, live_daily_count, dry_run_count, storno_count) using DST-safe Bratislava bounds."""
        day_start, day_end = bratislava_day_bounds(now_ts)
        today_date = bratislava_local_dt(now_ts).strftime("%Y-%m-%d")
        live_count = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM pilot_attempts "
                "WHERE mode = 'LIVE' AND counts_toward_daily_cap = 1 AND started_at >= ? AND started_at < ?",
                (day_start, day_end),
            ).fetchone()[0]
        )
        dry_count = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM pilot_attempts "
                "WHERE mode = 'DRY_RUN' AND started_at >= ? AND started_at < ?",
                (day_start, day_end),
            ).fetchone()[0]
        )
        storno_count = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM pilot_attempts "
                "WHERE mode = 'LIVE' AND status = 'STORNO_CONFIRMED' AND started_at >= ? AND started_at < ?",
                (day_start, day_end),
            ).fetchone()[0]
        )
        return (today_date, live_count, dry_count, storno_count)

    def get_today_live_count(self, *, now_ts: float | None = None) -> int:
        with self._lock:
            _, count, _, _ = self._today_counts_tx(self._now(now_ts))
            return count

    def _require_live_pair_tx(self, access_check: Callable[[str], bool] | None = None, *, pair=None) -> None:
        enabled = live.enabled(self.live_policy())
        if pair is not None:
            enabled = tuple(book for book in pair if book in enabled)
        if not has_accessible_live_pair(enabled, access_check):
            raise PilotPreconditionError("precondition_failed", "insufficient_live_books",
                                         reasons=["insufficient_live_books"])

    def _compute_live_blockers_tx(
        self,
        cfg: PilotConfigState,
        sessions: Mapping[str, SessionHealthResult],
        today_count: int,
        *,
        now_ts: float,
        session_action_active: bool,
        env: Mapping[str, str] | None = None,
        access_check: Callable[[str], bool] | None = None,
    ) -> tuple[bool, list[str], str | None]:
        eff_env = self._env if env is None else env
        master_env_ok = is_pilot_env_live_allowed(eff_env)
        blockers: list[str] = []
        if not master_env_ok:
            blockers.append("master_env_disabled")
        if cfg.halted:
            blockers.append("halted")
        blockers.extend(self._finance_blockers_tx())
        if session_action_active:
            blockers.append("execution_in_progress")
        # Global VNC detection across all session books; login freshness only for the pair.
        vnc_active_bm: str | None = None
        for bm in SESSION_BOOKMAKERS:
            if bm not in sessions:
                continue
            if sessions[bm].login_active or sessions[bm].status == PilotSessionStatus.LOGIN_IN_PROGRESS:
                vnc_active_bm = bm
                break
        enabled = live.enabled(self.live_policy())
        if not has_accessible_live_pair(enabled, access_check):
            blockers.append("insufficient_live_books")
        # v2 can arm only if the same two books are both current and accessible.
        # Legacy requires every configured login. VNC remains global for both.
        fresh = []
        session_blocks = []
        for bm in enabled:
            if bm not in sessions:
                session_blocks.append(f"session_{bm}_not_logged_in")
                continue
            s = sessions[bm]
            if (not s.logged_in or s.status != PilotSessionStatus.LOGGED_IN or s.auto_login_hold
                    or cfg.pilot_policy == PILOT_POLICY_V2 and s.needs_attention):
                session_blocks.append(f"session_{bm}_not_logged_in")
            elif (
                s.checked_at is None
                or (now_ts - float(s.checked_at)) > self.max_session_age_sec
                or float(s.checked_at) > now_ts + (0 if cfg.pilot_policy == PILOT_POLICY_V2 else 60.0)
            ):
                session_blocks.append(f"session_{bm}_stale")
            else:
                fresh.append(bm)
        if cfg.pilot_policy != PILOT_POLICY_V2 or not has_accessible_live_pair(fresh, access_check):
            blockers.extend(session_blocks)
        if vnc_active_bm is not None:
            blockers.append("vnc_login_active")
        return (master_env_ok, blockers, vnc_active_bm)

    def effective_mode(
        self,
        cfg: PilotConfigState,
        *,
        master_env_live_allowed: bool,
    ) -> PilotMode:
        if cfg.halted:
            return PilotMode.HALTED
        if cfg.live_enabled and not cfg.dry_run and master_env_live_allowed:
            return PilotMode.LIVE
        if cfg.dry_run and not cfg.live_enabled:
            return PilotMode.DRY_RUN
        return PilotMode.OFF

    def build_status(
        self,
        *,
        now_ts: float | None = None,
        env: Mapping[str, str] | None = None,
        recent_audit_count: int | None = None,
        access_check: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Build exact ``surebet.pilot.status.v1`` response dict (R21 locks #1-#4 + #10 §3.1)."""
        with self._lock:
            now = self._now(now_ts)
            # One WAL snapshot: promotion must never look like both guards are absent.
            with self._conn:
                self._conn.execute("BEGIN")
                cfg = self._read_config_tx()
                sessions = {bm: self._read_session_tx(bm) for bm in SESSION_BOOKMAKERS}
                session_action = self._conn.execute("SELECT started_at FROM pilot_session_action").fetchone()
                session_action_active = session_action is not None
                today_date, today_count, today_dry_count, today_storno_count = self._today_counts_tx(now)
            master_env_ok, blockers, vnc_active_bm = self._compute_live_blockers_tx(
                cfg, sessions, today_count, now_ts=now, env=env, session_action_active=session_action_active,
                access_check=access_check,
            )
            mode = self.effective_mode(cfg, master_env_live_allowed=master_env_ok)
            if recent_audit_count is None:
                recent_audit_count = int(self._conn.execute("SELECT COUNT(*) FROM pilot_attempts").fetchone()[0])

            recent_skips = self._read_recent_skips_tx(limit=10)
            active_hours = self._active_hours_state_tx(cfg, now)
            return {
                "schema": PILOT_STATUS_SCHEMA,
                "now": now,
                "mode": mode.value,
                "mode_label_sk": PILOT_MODE_LABELS_SK[mode],
                "live_enabled": cfg.live_enabled and (not cfg.halted) and master_env_ok,
                "dry_run": cfg.dry_run and (not cfg.halted),
                "master_env_live_allowed": master_env_ok,
                "allow_unverified_pilot": cfg.allow_unverified_pilot,
                "auto_keepalive_enabled": cfg.auto_keepalive_enabled,
                "auto_relogin_enabled": cfg.auto_relogin_enabled,
                "keepalive_interval_sec": cfg.keepalive_interval_sec,
                "keepalive_stagger_sec": PILOT_KEEPALIVE_STAGGER_SEC,
                "relogin_cooldown_sec": PILOT_RELOGIN_COOLDOWN_SEC,
                "active_hours_enabled": cfg.pilot_policy == PILOT_POLICY_V2 or cfg.active_hours_enabled,
                "active_hours": active_hours,
                "halted": cfg.halted,
                "halted_code": cfg.halted_code,
                "halted_reason": cfg.halted_reason,
                "halted_at": cfg.halted_at,
                "halted_attempt_id": cfg.halted_attempt_id,
                "active_attempt_id": cfg.active_attempt_id,
                "dry_run_pairs": [list(pair) for pair in PILOT_DRY_PAIRS],
                "allowed_pair": [PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER],
                "leg_order": [PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER],
                "timezone": PILOT_TIMEZONE,
                "today_date": today_date,
                "today_count": today_count,
                "today_dry_run_count": today_dry_count,
                "today_storno_count": today_storno_count,
                "daily_limit": cfg.daily_limit,
                "pilot_policy": cfg.pilot_policy,
                "pilot_policy_limits": asdict(PILOT_V2_LIMITS) if cfg.pilot_policy == PILOT_POLICY_V2 else None,
                "pilot_tickets_today": self._ticket_counts(now),
                "max_stake_eur": cfg.max_stake_eur,
                "hard_max_stake_eur": PILOT_HARD_MAX_STAKE_EUR,
                "whole_euro_only": True,
                "can_enable_live": len(blockers) == 0,
                "enable_live_blockers": blockers,
                "session_action_active": session_action_active,
                "session_action_started_at": session_action[0] if session_action else None,
                "vnc_active_bookmaker": vnc_active_bm,
                "sessions": {bm: sessions[bm].to_api_dict(now_ts=now) for bm in SESSION_BOOKMAKERS},
                "recent_audit_count": int(recent_audit_count),
                "last_skip": recent_skips[0] if recent_skips else None,
                "recent_skips": recent_skips,
            }

    # ------------------------------------------------------------------
    # Config Mutation, Halt Latch, Emergency Stop, Session Updates
    # ------------------------------------------------------------------

    def update_config(
        self,
        patch: Mapping[str, Any],
        *,
        authorize: Callable[[], None] | None = None,
        now_ts: float | None = None,
        env: Mapping[str, str] | None = None,
        recent_audit_count: int | None = None,
        access_check: Callable[[str], bool] | None = None,
        check_finance: Callable[[], tuple[str, str] | None] | None = None,
        expected_pilot_policy: str | None = None,
    ) -> dict[str, Any]:
        """Validate & atomically persist ``POST /api/pilot/config`` updates (R21 locks #1-#4)."""
        if not isinstance(patch, Mapping) or len(patch) == 0:
            raise PilotValidationError("invalid_field", "Config patch must be a non-empty JSON object")

        keys = set(patch.keys())
        immutable_hit = sorted(keys & _IMMUTABLE_CAP_FIELDS)
        if immutable_hit:
            raise PilotValidationError(
                "immutable_cap_field",
                f"Immutable pilot cap fields cannot be changed: {', '.join(immutable_hit)}",
                extra={"fields": immutable_hit},
            )
        secret_hit = sorted(k for k in keys if str(k).strip().lower() in _SECRET_FORBIDDEN_FIELDS)
        if secret_hit:
            raise PilotValidationError("unknown_field", "Secret or unsupported fields are forbidden")
        unknown_hit = sorted(keys - _ALLOWED_CONFIG_FIELDS)
        if unknown_hit:
            raise PilotValidationError(
                "unknown_field",
                f"Unknown config fields: {', '.join(unknown_hit)}",
                extra={"fields": unknown_hit},
            )

        # Validate field types strictly
        req_mode: str | None = None
        if "mode" in patch:
            raw_m = patch["mode"]
            if not isinstance(raw_m, str) or raw_m not in _CONFIG_MODES:
                raise PilotValidationError(
                    "invalid_field",
                    f"mode must be one of {sorted(_CONFIG_MODES)}, got {raw_m!r}",
                    extra={"fields": ["mode"]},
                )
            req_mode = raw_m

        req_policy: str | None = patch.get("pilot_policy")
        if "pilot_policy" in patch and req_policy not in (PILOT_POLICY_LEGACY, PILOT_POLICY_V2):
            raise PilotValidationError("invalid_field", "Unknown pilot_policy", extra={"fields": ["pilot_policy"]})

        for bfield in (
            "live_enabled",
            "dry_run",
            "allow_unverified_pilot",
            "acknowledge_halt",
            "auto_keepalive_enabled",
            "auto_relogin_enabled",
            "active_hours_enabled",
        ):
            if bfield in patch and type(patch[bfield]) is not bool:
                raise PilotValidationError(
                    "invalid_field",
                    f"{bfield} must be a boolean",
                    extra={"fields": [bfield]},
                )

        req_live: bool | None = patch.get("live_enabled")
        req_dry: bool | None = patch.get("dry_run")
        req_unver: bool | None = patch.get("allow_unverified_pilot")
        req_ack: bool | None = patch.get("acknowledge_halt")
        req_keepalive: bool | None = patch.get("auto_keepalive_enabled")
        req_relogin: bool | None = patch.get("auto_relogin_enabled")
        req_active_hours: bool | None = patch.get("active_hours_enabled")
        req_ack_reason: str | None = None

        req_ka_interval: int | None = None
        if "keepalive_interval_sec" in patch:
            raw_ka = patch["keepalive_interval_sec"]
            if (
                isinstance(raw_ka, bool)
                or not isinstance(raw_ka, int)
                or raw_ka < PILOT_MIN_KEEPALIVE_INTERVAL_SEC
                or raw_ka > PILOT_MAX_KEEPALIVE_INTERVAL_SEC
            ):
                raise PilotValidationError(
                    "invalid_field",
                    f"keepalive_interval_sec must be an integer in {PILOT_MIN_KEEPALIVE_INTERVAL_SEC}..{PILOT_MAX_KEEPALIVE_INTERVAL_SEC}",
                    extra={"fields": ["keepalive_interval_sec"]},
                )
            req_ka_interval = raw_ka

        if "acknowledge_reason" in patch:
            if req_ack is not True:
                raise PilotValidationError(
                    "invalid_field",
                    "acknowledge_reason is only allowed when acknowledge_halt=true",
                    extra={"fields": ["acknowledge_reason"]},
                )
            raw_ar = patch["acknowledge_reason"]
            if raw_ar is not None:
                if not isinstance(raw_ar, str) or not _is_printable_text(raw_ar, 256):
                    raise PilotValidationError(
                        "invalid_field",
                        "acknowledge_reason must be printable string <= 256 chars",
                        extra={"fields": ["acknowledge_reason"]},
                    )
                req_ack_reason = sanitize_pilot_text(raw_ar.strip())

        req_max_stake: int | None = None
        if "max_stake_eur" in patch:
            raw_ms = patch["max_stake_eur"]
            if isinstance(raw_ms, bool) or not isinstance(raw_ms, int) or raw_ms < PILOT_MIN_STAKE_EUR:
                raise PilotValidationError(
                    "invalid_field",
                    f"max_stake_eur must be an integer in {PILOT_MIN_STAKE_EUR}..{PILOT_HARD_MAX_STAKE_EUR}",
                    extra={"fields": ["max_stake_eur"]},
                )
            if raw_ms > PILOT_HARD_MAX_STAKE_EUR:
                raise PilotPreconditionError(
                    "cap_exceeded",
                    f"max_stake_eur={raw_ms} exceeds immutable hard ceiling {PILOT_HARD_MAX_STAKE_EUR} EUR",
                    reasons=["max_stake_exceeds_hard_cap"],
                    extra={"hard_max_stake_eur": PILOT_HARD_MAX_STAKE_EUR},
                )
            req_max_stake = raw_ms

        # Check contradictory combinations
        if req_live is True and req_dry is True:
            raise PilotValidationError("conflicting_fields", "live_enabled=true and dry_run=true conflict")
        if req_mode is not None:
            if req_mode == PilotMode.LIVE.value and (req_live is False or req_dry is True):
                raise PilotValidationError("conflicting_fields", "mode='live' conflicts with live_enabled/dry_run")
            if req_mode == PilotMode.DRY_RUN.value and (req_live is True or req_dry is False):
                raise PilotValidationError("conflicting_fields", "mode='dry_run' conflicts with live_enabled/dry_run")
            if req_mode == PilotMode.OFF.value and (req_live is True or req_dry is True):
                raise PilotValidationError("conflicting_fields", "mode='off' conflicts with live_enabled/dry_run")

        wants_live = (req_mode == PilotMode.LIVE.value) or (req_live is True)
        if req_ack is True and wants_live:
            raise PilotValidationError(
                "cannot_resume_and_enable_together",
                "Cannot clear halt and enable live in the same request; acknowledge halt first, then arm live",
            )

        if req_policy is not None and wants_live:
            raise PilotValidationError("conflicting_fields", "Select pilot_policy before arming live")

        with self._lock:
            now = self._now(now_ts)
            if authorize is not None:
                authorize()

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cfg = self._read_config_tx()
                self._require_policy_tx(cfg, expected_pilot_policy)
                if req_policy is not None and req_policy != cfg.pilot_policy:
                    self._require_idle_tx(cfg)
                    if cfg.live_enabled or self.pending_submits():
                        raise PilotConflictError("live_armed", "Najprv vypni LIVE a vyrieš otvorené podania.")
                    self._conn.execute("UPDATE pilot_config SET pilot_policy=? WHERE id=1", (req_policy,))
                sessions = {bm: self._read_session_tx(bm) for bm in SESSION_BOOKMAKERS}
                _, today_count, _, _ = self._today_counts_tx(now)

                new_halted = cfg.halted
                new_halted_code = cfg.halted_code
                new_halted_reason = cfg.halted_reason
                new_halted_at = cfg.halted_at
                new_halted_attempt_id = cfg.halted_attempt_id
                new_live = cfg.live_enabled
                new_dry = cfg.dry_run
                new_unver = cfg.allow_unverified_pilot if req_unver is None else req_unver
                new_max_stake = cfg.max_stake_eur if req_max_stake is None else req_max_stake
                new_keepalive = cfg.auto_keepalive_enabled if req_keepalive is None else req_keepalive
                new_relogin = cfg.auto_relogin_enabled if req_relogin is None else req_relogin
                new_ka_interval = cfg.keepalive_interval_sec if req_ka_interval is None else req_ka_interval
                new_active_hours = cfg.active_hours_enabled if req_active_hours is None else req_active_hours
                if (req_policy or cfg.pilot_policy) == PILOT_POLICY_V2 and req_active_hours is False:
                    raise PilotValidationError("invalid_field", "Pilot v2 vyžaduje aktívne hodiny.",
                                               extra={"fields": ["active_hours_enabled"]})

                if req_ack is True:
                    if cfg.halted and self._session_action_active_tx():
                        raise PilotConflictError("execution_in_progress", "Resolve the session action before HALT ack")
                    new_halted = False
                    new_halted_code = None
                    new_halted_reason = None
                    new_halted_at = None
                    new_halted_attempt_id = None
                    new_live = False
                    if req_mode is None and req_dry is None:
                        new_dry = False

                if req_mode == PilotMode.OFF.value:
                    new_live = False
                    new_dry = False
                elif req_mode == PilotMode.DRY_RUN.value:
                    new_live = False
                    new_dry = True
                elif req_mode == PilotMode.LIVE.value:
                    new_live = True
                    new_dry = False
                else:
                    if req_live is True:
                        new_live = True
                        new_dry = False
                    elif req_live is False:
                        new_live = False
                    if req_dry is True:
                        new_dry = True
                        new_live = False
                    elif req_dry is False:
                        new_dry = False

                if (new_halted and new_halted_code == PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED.value
                        and (req_mode == PilotMode.OFF.value or req_dry is False)):
                    # The owner's OFF also closes the pool, which this one code would keep warm.
                    new_halted_code = PilotAnomalyCode.OPERATOR_EMERGENCY_STOP.value

                # STOP/OFF must always remain available.  Conversely, never
                # acknowledge a halt or re-arm while its owner is still
                # unwinding the attempt.  This check shares the writer lock
                # with reserve_attempt and finalize_attempt across processes.
                if cfg.active_attempt_id is not None and (
                    (cfg.halted and req_ack is True)
                    or (new_live and not cfg.live_enabled)
                    or (new_dry and not cfg.dry_run)
                ):
                    raise PilotConflictError(
                        "execution_in_progress",
                        "Cannot acknowledge a halt or re-arm while a pilot attempt is active",
                        reasons=["execution_in_progress"],
                    )

                # Enforce strict preconditions when arming live (or trying dry_run/live while halted)
                arming_live = new_live and (wants_live or not cfg.live_enabled)
                if arming_live:
                    if new_halted:
                        raise PilotConflictError(
                            "pilot_halted",
                            "Pilot is halted; acknowledge_halt=true required before arming live",
                            reasons=["halted"],
                        )
                    master_env_ok, blockers, _ = self._compute_live_blockers_tx(
                        cfg, sessions, today_count, now_ts=now, env=env,
                        session_action_active=self._session_action_active_tx(),
                        access_check=access_check,
                    )
                    if not master_env_ok:
                        raise PilotPreconditionError(
                            "live_locked_by_env",
                            "Live execution is locked by PHASE_B_LIVE_EXECUTION!=1",
                            reasons=["master_env_disabled"],
                        )
                    if new_unver:
                        blockers.append("unverified_override_live_forbidden")
                    if self.pilot_policy == PILOT_POLICY_V2 and check_finance is None:
                        blockers.append("approval_invalid")
                    non_env_blockers = [b for b in blockers if b != "master_env_disabled"]
                    if non_env_blockers:
                        raise PilotPreconditionError(
                            "precondition_failed",
                            f"Cannot enable live execution: {', '.join(non_env_blockers)}",
                            reasons=non_env_blockers,
                        )
                elif new_dry and new_halted:
                    raise PilotConflictError(
                        "pilot_halted",
                        "Pilot is halted; acknowledge_halt=true required before enabling dry_run",
                        reasons=["halted"],
                    )

                self._conn.execute(
                    "UPDATE pilot_config SET "
                    "live_enabled = ?, dry_run = ?, allow_unverified_pilot = ?, max_stake_eur = ?, "
                    "halted = ?, halted_code = ?, halted_reason = ?, halted_at = ?, halted_attempt_id = ?, "
                    "auto_keepalive_enabled = ?, auto_relogin_enabled = ?, keepalive_interval_sec = ?, "
                    "active_hours_enabled = ?, updated_at = ? WHERE id = 1",
                    (
                        int(new_live),
                        int(new_dry),
                        int(new_unver),
                        new_max_stake,
                        int(new_halted),
                        new_halted_code,
                        new_halted_reason,
                        new_halted_at,
                        new_halted_attempt_id,
                        int(new_keepalive),
                        int(new_relogin),
                        new_ka_interval,
                        int(new_active_hours),
                        now,
                    ),
                )
                self._append_event_tx(
                    "config_updated",
                    now,
                    {
                        "live_enabled": new_live,
                        "dry_run": new_dry,
                        "allow_unverified_pilot": new_unver,
                        "max_stake_eur": new_max_stake,
                        "halted": new_halted,
                        "auto_keepalive_enabled": new_keepalive,
                        "auto_relogin_enabled": new_relogin,
                        "keepalive_interval_sec": new_ka_interval,
                        "active_hours_enabled": new_active_hours,
                        "pilot_policy": req_policy or cfg.pilot_policy,
                        "acknowledge_halt": bool(req_ack),
                        "acknowledge_reason": req_ack_reason,
                    },
                )
                # The filesystem veto can change independently of the SQLite lock.
                if arming_live:
                    checked = check_finance() if check_finance is not None else None
                    if cfg.pilot_policy == PILOT_POLICY_V2 and (
                            type(checked) is not tuple or not all(type(b) is str for b in checked)
                            or not live.valid_pair(checked, "LIVE")):
                        raise PilotPreconditionError("precondition_failed", reasons=["approval_invalid"])
                    self._require_live_pair_tx(access_check, pair=checked if cfg.pilot_policy == PILOT_POLICY_V2 else None)
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

            return self.build_status(now_ts=now, env=env, recent_audit_count=recent_audit_count,
                                     access_check=access_check)

    def _write_halt_tx(self, code: str, reason: str, now: float, attempt_id: str | None) -> None:
        """Store a sanitized stop and its audit event in the same writer transaction."""
        self._conn.execute(
            "UPDATE pilot_config SET "
            "live_enabled = 0, dry_run = 0, halted = 1, "
            "halted_code = ?, halted_reason = ?, halted_at = ?, halted_attempt_id = ?, "
            "updated_at = ? WHERE id = 1",
            (code, reason, now, attempt_id, now),
        )
        self._append_event_tx(
            "circuit_breaker_halt",
            now,
            {"code": code, "reason": reason, "attempt_id": attempt_id},
        )

    def latch_halt(
        self,
        *,
        code: str | PilotAnomalyCode,
        reason: str,
        attempt_id: str | None = None,
        preserve_existing_if_more_severe: bool = False,
        authorize: Callable[[], None] | None = None,
        now_ts: float | None = None,
        env: Mapping[str, str] | None = None,
        recent_audit_count: int | None = None,
    ) -> dict[str, Any]:
        """Atomically latch circuit-breaker STOP (`halted=True`, `live_enabled=False`, `dry_run=False`)."""
        code_str = code.value if isinstance(code, PilotAnomalyCode) else str(code).strip()
        if not code_str:
            code_str = PilotAnomalyCode.UNHANDLED_EXCEPTION.value
        clean_reason = sanitize_pilot_text((reason or code_str).strip())[:512]

        with self._lock:
            now = self._now(now_ts)
            if authorize is not None:
                authorize()

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cfg = self._read_config_tx()
                if (
                    preserve_existing_if_more_severe
                    and cfg.halted
                    and cfg.halted_code
                    and cfg.halted_code.strip().lower() not in (
                        PilotAnomalyCode.OPERATOR_EMERGENCY_STOP.value,
                        PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED.value,  # The mildest one: it keeps the pool.
                    )
                ):
                    # Preserve earlier more severe anomaly code/reason while ensuring live/dry are OFF.
                    self._conn.execute(
                        "UPDATE pilot_config SET live_enabled = 0, dry_run = 0, updated_at = ? WHERE id = 1",
                        (now,),
                    )
                    self._append_event_tx(
                        "halt_reinforced",
                        now,
                        {"existing_code": cfg.halted_code, "incoming_code": code_str, "reason": clean_reason},
                    )
                else:
                    self._write_halt_tx(code_str, clean_reason, now, attempt_id)
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

            return self.build_status(now_ts=now, env=env, recent_audit_count=recent_audit_count)

    def force_pilot_off(self, reason: str, *, now_ts: float | None = None) -> None:
        """Immediately force live_enabled=False and dry_run=False without clearing any existing halt."""
        clean_reason = sanitize_pilot_text((reason or "forced_off").strip())[:256]
        with self._lock:
            now = self._now(now_ts)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "UPDATE pilot_config SET live_enabled = 0, dry_run = 0, updated_at = ? WHERE id = 1",
                    (now,),
                )
                self._append_event_tx("pilot_forced_off", now, {"reason": clean_reason})
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def _session_action_active_tx(self) -> bool:
        return self._conn.execute("SELECT 1 FROM pilot_session_action").fetchone() is not None

    def session_action_active(self) -> bool:
        with self._lock:
            return self._session_action_active_tx()

    def _require_idle_tx(self, cfg: PilotConfigState, *, completing_vnc: str | None = None) -> None:
        """All three admissions serialize on BEGIN IMMEDIATE, including across processes."""
        if cfg.active_attempt_id is not None:
            raise PilotConflictError(
                "execution_in_progress",
                f"Another pilot attempt is already active: {cfg.active_attempt_id}",
                extra={"active_attempt_id": cfg.active_attempt_id},
            )
        if self._session_action_active_tx():
            raise PilotConflictError("execution_in_progress", "A session action is in progress")
        active = self._conn.execute(
            "SELECT bookmaker FROM pilot_sessions WHERE login_active = 1 OR status = 'login_in_progress' LIMIT 1"
        ).fetchone()
        if active is not None and active["bookmaker"] != completing_vnc:
            raise PilotConflictError(
                "vnc_login_active", "VNC login is in progress", extra={"active_bookmaker": active["bookmaker"]},
            )

    def session_io_owned(self) -> bool:
        return self._session_io_owner == threading.get_ident()

    @contextmanager
    def session_io(self, *, recovery: bool = False) -> Iterator[str]:
        with self._session_io_lock(recovery=recovery) as lock_id:
            self._session_io_owner = threading.get_ident()
            try:
                yield lock_id
            finally:
                self._sync_pending = None
                self._session_io_owner = None

    @contextmanager
    def _session_io_lock(self, *, recovery: bool) -> Iterator[str]:
        """One I/O owner across connections, without a SQLite transaction over the helper call.

        A crash drops the lock, not the durable login hold or abandoned manual claim.
        """
        if self._is_memory:
            if recovery:
                raise PilotConflictError("recovery_denied", "In-memory actions cannot survive a crash")
            if not self._memory_session_io.acquire(blocking=False):
                raise PilotConflictError("execution_in_progress", "Session action lock busy")
            try:
                yield ""
            finally:
                self._memory_session_io.release()
            return
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(self._session_lock_path, flags if recovery else flags | os.O_CREAT, 0o600)
        except FileNotFoundError:
            raise PilotConflictError("recovery_denied", "Missing session action lock") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise PilotUnavailableError("unavailable", "Invalid session action lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PilotConflictError("execution_in_progress", "Session action lock busy") from None
            # Never mistake an unlocked replacement file for proof about the original owner.
            yield f"{st.st_dev}:{st.st_ino}:"
        finally:
            os.close(fd)

    @contextmanager
    def session_action(self) -> Iterator[str]:
        """Reserve check/logout/login-start. Pass the private token only when promoting to VNC."""
        with self.session_io() as lock_id:
            owner = lock_id + secrets.token_hex(16)
            with self._sync_transaction():
                self._require_idle_tx(self._read_config_tx())
                inserted = self._conn.execute(
                    "INSERT INTO pilot_session_action(id, owner, started_at) VALUES (1, ?, ?)", (owner, self._now())
                )
                if inserted.rowcount != 1:
                    raise PilotConflictError("execution_in_progress", "Session action not reserved")
            try:
                yield owner
            finally:
                with self._lock:
                    if self._conn is None or self._conn.in_transaction:
                        raise PilotUnavailableError("unavailable", "Session action release unavailable")
                    self._conn.execute("DELETE FROM pilot_session_action WHERE id = 1 AND owner = ?", (owner,))

    def recover_orphan_session_action(self, *, expected_started_at: float, operator_confirmed: bool) -> None:
        """Ručná obnova po páde: STOP, oba režimy vypnuté, žiadny pokus ani VNC.

        Over zánik pôvodného procesu aj jeho helpera. Bez zaokrúhlenia načítaj
        ``SELECT started_at FROM pilot_session_action WHERE id = 1`` ako float.
        Až potom zavolaj túto metódu s týmto časom a operator_confirmed=True.
        Súbor .session-action.lock nemaž ani nenahrádzaj. Bez pôvodného zámku
        sa obnova odmietne. HALT zostáva aktívny až do samostatného potvrdenia.
        """
        if operator_confirmed is not True:
            raise PilotConflictError("recovery_denied", "Explicit operator confirmation required")
        started = require_finite_ts(expected_started_at, "expected_started_at")
        with self.session_io(recovery=True) as lock_id, self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            cfg = self._read_config_tx()
            if not cfg.halted or cfg.live_enabled or cfg.dry_run:
                raise PilotConflictError("recovery_denied", "STOP with live and dry-run off required")
            deleted = self._conn.execute(
                "DELETE FROM pilot_session_action WHERE id = 1 AND started_at = ? AND owner GLOB ?",
                (started, lock_id + "*"),
            )
            if deleted.rowcount != 1:
                raise PilotConflictError("recovery_denied", "No matching guarded session action")
            self._require_idle_tx(cfg)
            if self._conn.execute("SELECT 1 FROM pilot_attempts WHERE status = 'IN_PROGRESS' LIMIT 1").fetchone():
                raise PilotConflictError("execution_in_progress", "An attempt is still in progress")
            self._append_event_tx("orphan_session_action_recovered", self._now(), {"started_at": started})

    def update_session_state(
        self,
        bookmaker: str,
        snapshot: SessionHealthResult | Mapping[str, Any],
        *,
        now_ts: float | None = None,
        session_action_owner: str | None = None,
        confirmed_vnc_stop: bool = False,
        observation: _SyncRead | None = None,
    ) -> tuple[SessionHealthResult, bool]:
        """Persist per-bookmaker session snapshot.

        Returns ``(session, halt_triggered)``. If live mode was armed and a pair
        session (FortunaSK/NikeSK) unexpectedly dropped (logged_out or
        needs_attention), immediately latches circuit-breaker HALT.
        Extra books only block execution during VNC and never trigger HALT.
        """
        bm = validate_session_bookmaker(bookmaker)
        with self._lock:
            now = self._now(now_ts)
            explicit_clear_last_login = False
            explicit_keys: set[str] = set()
            if isinstance(snapshot, SessionHealthResult):
                if snapshot.bookmaker != bm:
                    raise PilotValidationError("invalid_bookmaker", "SessionHealthResult bookmaker mismatch")
                sess = snapshot
                if sess.logged_in:
                    verdict, anomaly, reason = _session_verdict(sess)
                    if verdict != PilotSessionStatus.LOGGED_IN:
                        sess = replace(sess, logged_in=False, status=PilotSessionStatus.NEEDS_ATTENTION,
                                       needs_attention=True, attention_reason=reason or "session_unconfirmed",
                                       anomaly_code=anomaly, balance_minor=None)
                if sess.last_keepalive_at is not None:
                    explicit_keys.add("last_keepalive_at")
                if sess.keepalive_status != "idle":
                    explicit_keys.add("keepalive_status")
                if sess.keepalive_reason is not None:
                    explicit_keys.add("keepalive_reason")
                if sess.auto_relogin_status != "idle":
                    explicit_keys.add("auto_relogin_status")
                if sess.auto_relogin_reason is not None:
                    explicit_keys.add("auto_relogin_reason")
                if sess.auto_relogin_attempted_at is not None:
                    explicit_keys.add("auto_relogin_attempted_at")
                if sess.auto_relogin_cooldown_until is not None:
                    explicit_keys.add("auto_relogin_cooldown_until")
                if sess.manual_vnc_required:
                    explicit_keys.add("manual_vnc_required")
            elif isinstance(snapshot, Mapping):
                explicit_keys = set(snapshot.keys())
                st_enum, anomaly, att_reason = _session_verdict(snapshot)
                profile_exists = snapshot.get("profile_exists") is not False
                logged_in = st_enum == PilotSessionStatus.LOGGED_IN
                bal_minor = snapshot.get("balance_minor", snapshot.get("balance_cents"))
                if isinstance(bal_minor, bool) or (bal_minor is not None and (not isinstance(bal_minor, int) or bal_minor < 0)):
                    bal_minor = None
                if not logged_in:
                    bal_minor = None
                needs_att = st_enum == PilotSessionStatus.NEEDS_ATTENTION
                login_active = bool(snapshot.get("login_active") or st_enum == PilotSessionStatus.LOGIN_IN_PROGRESS)
                # Preserve old observations for stale-state diagnostics. Imports need
                # fresh evidence and future writes still fail validation at the store.
                max_age = self.max_session_age_sec if snapshot.get("mode") == "report" else math.inf
                checked_at = session_observation_time(snapshot, now, max_age)
                if checked_at is None and any(
                    (parse_timestamp_float(snapshot.get(key)) or 0) > now + 60
                    for key in ("observed_at", "checked_at", "last_checked_at")
                ):
                    raise PilotValidationError("invalid_timestamp", "Session timestamp is more than 60s in the future")
                if snapshot.get("currency") != "EUR" or not any(k in snapshot for k in ("checked_at", "last_checked_at")):
                    bal_minor = None
                if checked_at is None and st_enum in (PilotSessionStatus.LOGGED_IN, PilotSessionStatus.LOGGED_OUT):
                    st_enum, anomaly, att_reason = PilotSessionStatus.NEEDS_ATTENTION, PilotAnomalyCode.UNCERTAIN, "session_unconfirmed"
                    logged_in, needs_att, bal_minor = False, True, None
                last_login_at = parse_timestamp_float(snapshot.get("last_login_at"))
                explicit_clear_last_login = (
                    "last_login_at" in snapshot
                    and snapshot["last_login_at"] is None
                    and not logged_in
                    and st_enum == PilotSessionStatus.LOGGED_OUT
                )
                raw_vnc_started = snapshot.get("vnc_started_at")
                raw_vnc_bind = snapshot.get("vnc_bind")
                raw_vnc_port = snapshot.get("vnc_port")
                raw_vnc_url = snapshot.get("vnc_url")
                raw_vnc_ssh = snapshot.get("vnc_ssh_tunnel_cmd")
                raw_vnc_idle = snapshot.get("vnc_idle_timeout_sec")
                vnc_obj = snapshot.get("vnc")
                if isinstance(vnc_obj, Mapping):
                    login_active = login_active or bool(vnc_obj.get("active"))
                    if raw_vnc_started is None:
                        raw_vnc_started = vnc_obj.get("started_at")
                    if raw_vnc_bind is None:
                        raw_vnc_bind = vnc_obj.get("bind")
                    if raw_vnc_port is None:
                        raw_vnc_port = vnc_obj.get("port")
                    if raw_vnc_url is None:
                        raw_vnc_url = vnc_obj.get("vnc_url")
                    if raw_vnc_ssh is None:
                        raw_vnc_ssh = vnc_obj.get("ssh_tunnel_cmd")
                    if raw_vnc_idle is None:
                        raw_vnc_idle = vnc_obj.get("idle_timeout_sec")
                vnc_started_at = parse_timestamp_float(raw_vnc_started) if login_active else None
                vnc_port_val: int | None = None
                if login_active and isinstance(raw_vnc_port, int) and not isinstance(raw_vnc_port, bool) and 5900 <= raw_vnc_port <= 5999:
                    vnc_port_val = raw_vnc_port
                vnc_idle_val: int | None = None
                if login_active and isinstance(raw_vnc_idle, int) and not isinstance(raw_vnc_idle, bool) and 30 <= raw_vnc_idle <= 3600:
                    vnc_idle_val = raw_vnc_idle
                vnc_bind_val = str(raw_vnc_bind).strip() if (login_active and isinstance(raw_vnc_bind, str) and raw_vnc_bind.strip()) else None
                vnc_url_val = str(raw_vnc_url).strip() if (login_active and isinstance(raw_vnc_url, str) and raw_vnc_url.strip()) else None
                vnc_ssh_val = str(raw_vnc_ssh).strip() if (login_active and isinstance(raw_vnc_ssh, str) and raw_vnc_ssh.strip()) else None
                ka_ts = parse_timestamp_float(snapshot.get("last_keepalive_at"))
                ka_st_raw = str(snapshot.get("keepalive_status") or "idle").strip().lower()
                ka_st = ka_st_raw if ka_st_raw in PILOT_KEEPALIVE_STATUSES else "idle"
                ka_reason = str(snapshot["keepalive_reason"]) if snapshot.get("keepalive_reason") is not None else None
                ar_st_raw = str(snapshot.get("auto_relogin_status") or "idle").strip().lower()
                ar_st = ar_st_raw if ar_st_raw in PILOT_RELOGIN_STATUSES else "idle"
                ar_reason = str(snapshot["auto_relogin_reason"]) if snapshot.get("auto_relogin_reason") is not None else None
                ar_att_ts = parse_timestamp_float(snapshot.get("auto_relogin_attempted_at"))
                ar_cd_ts = parse_timestamp_float(snapshot.get("auto_relogin_cooldown_until"))
                manual_vnc_val = bool(snapshot.get("manual_vnc_required", False))
                sess = SessionHealthResult(
                    bookmaker=bm,
                    status=st_enum,
                    logged_in=logged_in,
                    checked_at=checked_at,
                    balance_minor=bal_minor,
                    needs_attention=needs_att,
                    attention_reason=att_reason,
                    anomaly_code=anomaly,
                    last_login_at=last_login_at,
                    login_active=login_active,
                    vnc_started_at=vnc_started_at,
                    vnc_bind=vnc_bind_val,
                    vnc_port=vnc_port_val,
                    vnc_url=vnc_url_val,
                    vnc_ssh_tunnel_cmd=vnc_ssh_val,
                    vnc_idle_timeout_sec=vnc_idle_val,
                    profile_exists=profile_exists,
                    detail=str(snapshot.get("detail", snapshot.get("reason", "")) or ""),
                    last_keepalive_at=ka_ts,
                    keepalive_status=ka_st,
                    keepalive_reason=ka_reason,
                    auto_relogin_status=ar_st,
                    auto_relogin_reason=ar_reason,
                    auto_relogin_attempted_at=ar_att_ts,
                    auto_relogin_cooldown_until=ar_cd_ts,
                    manual_vnc_required=manual_vnc_val,
                )
            else:
                raise PilotValidationError("invalid_field", "snapshot must be SessionHealthResult or mapping")

            # Fail closed on future-skewed checked_at (> now + 60s)
            if sess.checked_at is not None and float(sess.checked_at) > now + 60.0:
                raise PilotValidationError(
                    "invalid_timestamp",
                    f"Session checked_at for {bm} is more than 60s in the future",
                )

            halt_triggered = False
            grant = None
            with self._sync_transaction():
                prev = self._read_session_tx(bm)
                cfg = self._read_config_tx()
                verify_read = (observation is not None and observation.verified is not None
                               and sess.logged_in and not sess.login_active and not sess.needs_attention
                               and not sess.manual_vnc_required and sess.currency == "EUR"
                               and (sess.checked_at, sess.balance_minor) == observation.verified)
                if verify_read and not self._owns_read_tx(bm, observation):
                    # A different writer superseded this read during I/O.
                    raise PilotConflictError("observation_superseded", "Session observation superseded")
                if (prev.auto_login_hold and sess.logged_in
                        and (sess.checked_at is None or not now - self.max_session_age_sec <= sess.checked_at <= now + 60)):
                    raise PilotConflictError("stale_session_observation", "Fresh evidence required to lift a hold")
                if confirmed_vnc_stop and not prev.login_active:
                    raise PilotConflictError("vnc_stop_stale", "VNC reservation no longer active")
                if session_action_owner is not None:
                    if (
                        not sess.login_active
                        or sess.status not in (PilotSessionStatus.LOGIN_IN_PROGRESS, PilotSessionStatus.NEEDS_ATTENTION)
                        or not isinstance(session_action_owner, str)
                        or not session_action_owner
                        or not session_action_owner.isascii()
                    ):
                        raise PilotConflictError("execution_in_progress", "Invalid session action promotion")
                    consumed = self._conn.execute(
                        "DELETE FROM pilot_session_action WHERE id = 1 AND owner = ?", (session_action_owner,)
                    )
                    if consumed.rowcount != 1:
                        raise PilotConflictError("execution_in_progress", "No matching session action")
                if sess.login_active or sess.status == PilotSessionStatus.LOGIN_IN_PROGRESS:
                    # Only the pending book can fill in the helper's start time after reservation.
                    completing = sess.vnc_started_at is not None and prev.vnc_started_at is None
                    self._require_idle_tx(cfg, completing_vnc=bm if completing else None)
                elif prev.login_active or prev.status == PilotSessionStatus.LOGIN_IN_PROGRESS:
                    # A late check/keepalive must not implicitly close a pending or uncertain login.
                    if not (isinstance(snapshot, Mapping) and snapshot.get("login_active") is False
                            and confirmed_vnc_stop is True):
                        raise PilotConflictError("vnc_login_active", "Explicit login-stop required")
                last_login = sess.last_login_at
                if last_login is None:
                    last_login = now if (sess.logged_in and not prev.logged_in) else prev.last_login_at
                    if explicit_clear_last_login or (sess.status == PilotSessionStatus.LOGGED_OUT and sess.detail == "logout"):
                        last_login = None

                # Only a confirmed stop can clear an active VNC reservation.
                eff_vnc_started = sess.vnc_started_at if sess.login_active else None
                eff_vnc_bind = sess.vnc_bind if sess.login_active else None
                eff_vnc_port = sess.vnc_port if sess.login_active else None
                eff_vnc_url = sess.vnc_url if sess.login_active else None
                eff_vnc_ssh = sess.vnc_ssh_tunnel_cmd if sess.login_active else None
                eff_vnc_idle = sess.vnc_idle_timeout_sec if sess.login_active else None

                is_explicit_logout = sess.status == PilotSessionStatus.LOGGED_OUT and sess.detail == "logout"
                if is_explicit_logout:
                    eff_last_ka = None
                    eff_ka_status = "idle"
                    eff_ka_reason = None
                    eff_ar_status = "idle"
                    eff_ar_reason = None
                    eff_ar_attempted = None
                    eff_ar_cooldown = None
                    eff_manual_vnc = False
                else:
                    eff_last_ka = sess.last_keepalive_at if "last_keepalive_at" in explicit_keys else prev.last_keepalive_at
                    eff_ka_status = sess.keepalive_status if "keepalive_status" in explicit_keys else prev.keepalive_status
                    eff_ka_reason = sess.keepalive_reason if "keepalive_reason" in explicit_keys else prev.keepalive_reason
                    eff_ar_status = sess.auto_relogin_status if "auto_relogin_status" in explicit_keys else prev.auto_relogin_status
                    eff_ar_reason = sess.auto_relogin_reason if "auto_relogin_reason" in explicit_keys else prev.auto_relogin_reason
                    eff_ar_attempted = (
                        sess.auto_relogin_attempted_at
                        if "auto_relogin_attempted_at" in explicit_keys
                        else prev.auto_relogin_attempted_at
                    )
                    eff_ar_cooldown = (
                        sess.auto_relogin_cooldown_until
                        if "auto_relogin_cooldown_until" in explicit_keys
                        else prev.auto_relogin_cooldown_until
                    )
                    eff_manual_vnc = (
                        sess.manual_vnc_required
                        if "manual_vnc_required" in explicit_keys
                        else prev.manual_vnc_required
                    )
                    # Confirmed logged_in (manual VNC check, keepalive, or successful auto-relogin)
                    # automatically clears manual_vnc_required and stale anti-lockout cooldown.
                    if sess.logged_in:
                        eff_manual_vnc = False
                        eff_ar_cooldown = None
                        if "auto_relogin_status" not in explicit_keys and eff_ar_status in (
                            "manual_vnc_required",
                            "failed",
                            "cooldown",
                        ):
                            eff_ar_status = "idle"
                            eff_ar_reason = None
                        if "keepalive_status" not in explicit_keys and eff_ka_status in ("relogin_failed", "logged_out", "needs_attention"):
                            eff_ka_status = "idle"
                            eff_ka_reason = None

                updated = self._conn.execute(
                    "UPDATE pilot_sessions SET "
                    "status = ?, logged_in = ?, needs_attention = ?, attention_reason = ?, "
                    "balance_minor = ?, currency = 'EUR', last_checked_at = ?, last_login_at = ?, "
                    "login_active = ?, vnc_started_at = ?, vnc_bind = ?, vnc_port = ?, "
                    "vnc_url = ?, vnc_ssh_tunnel_cmd = ?, vnc_idle_timeout_sec = ?, "
                    "last_keepalive_at = ?, keepalive_status = ?, keepalive_reason = ?, "
                    "auto_relogin_status = ?, auto_relogin_reason = ?, auto_relogin_attempted_at = ?, "
                    "auto_relogin_cooldown_until = ?, manual_vnc_required = ?, detail = ?, updated_at = ? "
                    "WHERE bookmaker = ?",
                    (
                        sess.status.value,
                        int(sess.logged_in),
                        int(sess.needs_attention),
                        sess.attention_reason,
                        sess.balance_minor if sess.currency == "EUR" and sess.checked_at is not None else None,
                        sess.checked_at,
                        last_login,
                        int(sess.login_active),
                        eff_vnc_started,
                        eff_vnc_bind,
                        eff_vnc_port,
                        eff_vnc_url,
                        eff_vnc_ssh,
                        eff_vnc_idle,
                        eff_last_ka,
                        eff_ka_status,
                        eff_ka_reason,
                        eff_ar_status,
                        eff_ar_reason,
                        eff_ar_attempted,
                        eff_ar_cooldown,
                        int(eff_manual_vnc),
                        session_reason_code(sess.detail) if sess.detail else "",
                        now,
                        bm,
                    ),
                )

                self._update_login_hold_tx(self._read_session_tx(bm), now)
                if sess.logged_in or is_explicit_logout:
                    self._conn.execute("DELETE FROM pilot_session_alert WHERE bookmaker = ?", (bm,))

                if eff_ar_status == "ok" and "auto_relogin_attempted_at" in explicit_keys and eff_ar_attempted == now:
                    self._append_event_tx("auto_login_submitted", eff_ar_attempted, {"bookmaker": bm, "logged_in": True})

                if session_action_owner is not None and updated.rowcount != 1:
                    raise PilotConflictError("execution_in_progress", "VNC promotion not persisted")

                # Pair-only execution gate: extra session-book drops never HALT.
                if (
                    bm in live.enabled(self.live_policy())
                    and cfg.live_enabled
                    and not sess.logged_in
                    and sess.status != PilotSessionStatus.LOGIN_IN_PROGRESS
                ):
                    halt_triggered = True
                    anom = (
                        sess.anomaly_code.value
                        if sess.anomaly_code != PilotAnomalyCode.NONE
                        else (
                            PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA.value
                            if sess.needs_attention
                            else PilotAnomalyCode.LOGGED_OUT.value
                        )
                    )
                    hreason = f"Unexpected session loss on {bm}: {sess.attention_reason or sess.status.value}"
                    self._conn.execute(
                        "UPDATE pilot_config SET "
                        "live_enabled = 0, dry_run = 0, halted = 1, "
                        "halted_code = ?, halted_reason = ?, halted_at = ?, updated_at = ? WHERE id = 1",
                        (anom, sanitize_pilot_text(hreason), now, now),
                    )
                    self._append_event_tx(
                        "session_drop_halt",
                        now,
                        {"bookmaker": bm, "status": sess.status.value, "code": anom},
                    )

                if verify_read and cfg.active_attempt_id is None:
                    stored = self._read_session_tx(bm)
                    rev, current = self._sync_state_tx(bm)
                    if (updated.rowcount != 1 or current is not None or rev <= observation.revision
                            or (stored.checked_at, stored.balance_minor) != observation.verified
                            or stored.currency != "EUR" or not stored.logged_in or stored.auto_login_hold):
                        raise PilotUnavailableError("unavailable", "Unconfirmed session write")
                    self._conn.execute("UPDATE pilot_sync_evidence_v1 SET grant_rev=rev WHERE bookmaker=?", (bm,))
                    if self._sync_state_tx(bm) != (rev, rev):
                        raise PilotUnavailableError("unavailable", "Unconfirmed session evidence")
                    grant = rev

            if grant is not None:
                self._sync_grants[bm] = grant
                self._sync_pending = None
            return (self._read_session_tx(bm), halt_triggered)

    def record_keepalive_defer(
        self,
        bookmaker: str,
        *,
        status: str,
        reason: str | None = None,
        now_ts: float | None = None,
    ) -> SessionHealthResult:
        """Record a clean non-halting keep-alive skip (CPU PSI / MemAvailable / busy lock).

        NEVER overwrites ``logged_in``, ``last_checked_at``, ``balance_minor``, or ``halted``.
        """
        bm = validate_session_bookmaker(bookmaker)
        st_clean = str(status or "deferred_busy").strip().lower()
        if st_clean not in ("deferred_cpu_psi", "deferred_busy", "error"):
            st_clean = "deferred_busy"
        clean_reason = session_reason_code(reason or st_clean)
        with self._lock:
            now = self._now(now_ts)
            with self._sync_transaction():
                read = self._sync_pending if self.session_io_owned() else None
                prior = None
                if read is not None and read.clean_skip and self._owns_read_tx(bm, read):
                    prior = read.previous
                elif read is None and st_clean == "deferred_busy" and clean_reason in (
                        "execution_in_progress", "vnc_login_active", "lock_busy", "warm_slot_warming"):
                    prior = self._sync_state_tx(bm)[1]
                result = self._conn.execute(
                    "UPDATE pilot_sessions SET keepalive_status = ?, keepalive_reason = ?, updated_at = ? "
                    "WHERE bookmaker = ?",
                    (st_clean, clean_reason, now, bm),
                )
                if prior is not None and result.rowcount == 1:
                    self._conn.execute("UPDATE pilot_sync_evidence_v1 SET grant_rev=? WHERE bookmaker=?", (prior, bm))
                if read is not None and read.book == bm:
                    self._sync_pending = None
            return self._read_session_tx(bm)

    def claim_stopped_probe(self, bookmaker: str, *, hold: str, now: float, interval: float) -> bool:
        """Bound even a deferred or interrupted read, without refreshing authentication."""
        if hold not in READ_ONLY_HOLDS:
            return False
        with self._lock:
            return self._conn.execute(
                "UPDATE pilot_sessions SET updated_at=? WHERE bookmaker=? AND auto_login_hold=? "
                "AND updated_at<=? AND NOT EXISTS (SELECT 1 FROM pilot_session_action) "
                "AND NOT EXISTS (SELECT 1 FROM pilot_sessions WHERE login_active=1)",
                (now, validate_session_bookmaker(bookmaker), hold, now - interval),
            ).rowcount == 1

    def claim_session_alert(self, bookmaker: str, *, now: float, reason: str | None = None,
                            attempted: bool = False, halted: bool = False) -> dict[str, Any] | None:
        """One durable episode per book. Reserve the next send before releasing the DB lock."""
        bm = validate_session_bookmaker(bookmaker)
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            sess = self._read_session_tx(bm)
            if sess.logged_in or sess.login_active or sess.auto_login_hold == "logout":
                return None
            if reason:
                # Only a new HALT can supersede an outstanding notification.
                self._conn.execute(
                    "INSERT OR REPLACE INTO pilot_session_alert(bookmaker,reason,attempted,halted,due) "
                    "SELECT ?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM pilot_session_alert "
                    "WHERE bookmaker=? AND halted>=?)",
                    (bm, session_reason_code(reason), int(attempted), int(halted), now, bm, int(halted)),
                )
            row = self._conn.execute(
                "SELECT * FROM pilot_session_alert WHERE bookmaker=? AND delivered=0 AND tries<3 AND due<=?",
                (bm, now),
            ).fetchone()
            if not row:
                return None
            code = session_reason_code(row["reason"])
            self._conn.execute(
                "UPDATE pilot_session_alert SET reason=?,tries=tries+1,due=? WHERE id=?",
                (code, now + (60 if row["tries"] == 0 else 300), row["id"]),
            )
            return {**row, "reason": code}

    def pending_session_alerts(self, now: float) -> tuple[str, ...]:
        with self._lock:
            return tuple(row[0] for row in self._conn.execute(
                "SELECT bookmaker FROM pilot_session_alert WHERE delivered=0 AND tries<3 AND due<=?", (now,)))

    def confirm_session_alert(self, alert_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE pilot_session_alert SET delivered=1 WHERE id=?", (alert_id,))

    def _mark_auto_login(self, bookmaker: str, event: str, at: float, attempted_at: float | None) -> bool:
        bm = validate_auto_relogin_bookmaker(bookmaker)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                sess = self._read_session_tx(bm)
                pending = "auto_relogin_outcome_unknown"
                if event == "auto_login_reserved":
                    cfg = self._read_config_tx()
                    if (not cfg.auto_relogin_enabled or sess.auto_login_hold or self._session_action_active_tx()
                            or self._conn.execute("SELECT 1 FROM pilot_sessions WHERE login_active=1").fetchone()
                            or at < (sess.auto_relogin_cooldown_until or 0)
                            or (sess.auto_relogin_attempted_at is not None
                                and at < sess.auto_relogin_attempted_at + PILOT_RELOGIN_COOLDOWN_SEC)
                            or self.count_auto_logins(bm, since=at - 86400) >= MAX_AUTO_LOGINS_PER_DAY):
                        self._conn.execute("ROLLBACK")
                        return False
                    hold = pending
                elif sess.auto_login_hold != pending or sess.auto_relogin_attempted_at != at:
                    self._conn.execute("ROLLBACK")
                    return False
                else:
                    hold = None
                read = self._sync_pending
                releasing = (event == "auto_login_released" and read is not None
                             and self._owns_read_tx(bm, read))
                self._conn.execute(
                    "UPDATE pilot_sessions SET auto_relogin_attempted_at = ?, auto_login_hold = ? WHERE bookmaker = ?",
                    (attempted_at, hold, bm))
                self._append_event_tx(event, at, {"bookmaker": bm})
                owned = self.session_io_owned()
                if owned:
                    rev, _ = self._sync_state_tx(bm)
                self._conn.execute("COMMIT")
                if owned:
                    if event == "auto_login_reserved":
                        self._sync_pending = _SyncRead(bm, rev, None, login_reserved=True)
                    elif releasing:
                        # The same attempt released its own hold after a proven no-submit.
                        read.revision = rev
                return True
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def reserve_auto_login(self, bookmaker: str, *, now_ts: float | None = None) -> bool:
        """Count one automatic login before it can be submitted, so a crash can never hide it.

        Returns False, with nothing reserved, while a hold is latched.
        """
        now = self._now(now_ts)
        return self._mark_auto_login(bookmaker, "auto_login_reserved", now, now)

    def release_auto_login(self, bookmaker: str, *, reserved_at: float, previous: float | None) -> None:
        """Give the reservation back. Call only with proof that no login was submitted."""
        self._mark_auto_login(bookmaker, "auto_login_released", reserved_at, previous)

    def record_driver_connection_lost(
        self,
        *,
        attempt_id: str,
        detail: str = "",
        now_ts: float | None = None,
        halt_code: str | None = None,
        halt_reason: str = "",
    ) -> int:
        """Append one durable `driver_connection_lost` event; return the count inside the window (incl. this one).

        With `halt_code` given, reaching `DRIVER_LOST_HALT_THRESHOLD` latches the
        circuit-breaker HALT in the SAME transaction, so a crash between the event and
        the latch can never strand the repeat-offender threshold.
        """
        now = self._now(now_ts)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._append_event_tx(
                    DRIVER_CONNECTION_LOST_CODE,
                    now,
                    {"attempt_id": str(attempt_id), "detail": sanitize_pilot_text(str(detail))[:240]},
                )
                count = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM pilot_config_events WHERE event_type = ? AND recorded_at > ?",
                        (DRIVER_CONNECTION_LOST_CODE, now - DRIVER_LOST_WINDOW_SEC),
                    ).fetchone()[0]
                )
                if halt_code and count >= DRIVER_LOST_HALT_THRESHOLD and not self._read_config_tx().halted:
                    # Never overwrite an existing (operator or more severe) halt code.
                    self._write_halt_tx(
                        str(halt_code),
                        sanitize_pilot_text((halt_reason or str(halt_code)).strip())[:512],
                        now,
                        str(attempt_id),
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        return count

    def driver_connection_lost_cooldown_remaining(self, *, now_ts: float | None = None) -> float:
        """Seconds until the DRY-RUN driver-loss cooldown expires (0.0 when none is active)."""
        now = self._now(now_ts)
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(recorded_at) FROM pilot_config_events WHERE event_type = ?",
                (DRIVER_CONNECTION_LOST_CODE,),
            ).fetchone()
        last = float(row[0]) if row is not None and row[0] is not None else 0.0
        if last <= 0.0:
            return 0.0
        return max(0.0, DRIVER_LOST_COOLDOWN_SEC - (now - last))

    def count_auto_logins(self, bookmaker: str, *, since: float) -> int:
        with self._lock:
            return int(self._conn.execute(
                "SELECT COALESCE(SUM(CASE event_type WHEN 'auto_login_reserved' THEN 1 WHEN 'auto_login_released' THEN -1 "
                "ELSE 0 END), 0) FROM pilot_config_events "
                "WHERE recorded_at > ? AND json_extract(details_json, '$.bookmaker') = ?",
                (float(since), validate_session_bookmaker(bookmaker)),
            ).fetchone()[0])

    def record_relogin_failure(
        self,
        bookmaker: str,
        *,
        reason: str,
        attempted_at: float | None = None,
        cooldown_sec: int = PILOT_RELOGIN_COOLDOWN_SEC,
        cooldown_from: float | None = None,
        auto_relogin_attempted: bool = True,
        now_ts: float | None = None,
    ) -> tuple[SessionHealthResult, bool]:
        """Atomically latch durable cooldown + ``manual_vnc_required`` + HALT if live pilot armed.

        Attempted auto-relogins accept the 6 SK auto-relogin bookmakers (never Stake);
        read-only checks (``auto_relogin_attempted=False``) accept any session bookmaker.
        ``cooldown_from`` (read-only checks only) counts the pause from the last submitted login.
        """
        bm = validate_session_bookmaker(bookmaker) if not auto_relogin_attempted else validate_auto_relogin_bookmaker(bookmaker)
        clean_reason = session_reason_code(reason or "login_failed")
        eff_cd_sec = max(PILOT_RELOGIN_COOLDOWN_SEC, int(cooldown_sec))
        with self._lock:
            now = self._now(now_ts)
            att_ts = require_finite_ts(attempted_at, "attempted_at") if attempted_at is not None else now
            start = now if cooldown_from is None or auto_relogin_attempted else min(now, float(cooldown_from))
            cooldown_until = start + float(eff_cd_sec)
            halt_triggered = False
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                prev = self._read_session_tx(bm)
                cfg = self._read_config_tx()
                eff_attempted = att_ts if auto_relogin_attempted else prev.auto_relogin_attempted_at
                self._conn.execute(
                    "UPDATE pilot_sessions SET "
                    "status = 'needs_attention', logged_in = 0, needs_attention = 1, attention_reason = ?, "
                    "balance_minor = NULL, last_checked_at = ?, "
                    "keepalive_status = ?, keepalive_reason = ?, "
                    "auto_relogin_status = 'manual_vnc_required', auto_relogin_reason = ?, "
                    "auto_relogin_attempted_at = ?, auto_relogin_cooldown_until = ?, "
                    "manual_vnc_required = 1, detail = ?, updated_at = ? "
                    "WHERE bookmaker = ?",
                    (
                        clean_reason,
                        now,
                        "relogin_failed" if auto_relogin_attempted else "needs_attention",
                        clean_reason,
                        clean_reason,
                        eff_attempted,
                        cooldown_until,
                        clean_reason,
                        now,
                        bm,
                    ),
                )
                self._update_login_hold_tx(self._read_session_tx(bm), now)
                if auto_relogin_attempted:
                    self._append_event_tx("auto_login_submitted", att_ts, {"bookmaker": bm, "logged_in": False})
                self._append_event_tx(
                    "session_manual_vnc_required",
                    now,
                    {
                        "bookmaker": bm,
                        "reason": clean_reason,
                        "auto_relogin_attempted": bool(auto_relogin_attempted),
                        "cooldown_sec": eff_cd_sec,
                    },
                )
                if bm in live.enabled(self.live_policy()) and cfg.live_enabled:
                    halt_triggered = True
                    low_r = clean_reason.lower()
                    if any(tok in low_r for tok in ("2fa", "captcha", "otp", "sms")):
                        anom = PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA.value
                    elif any(tok in low_r for tok in ("waf", "403", "429", "cloudflare")):
                        anom = PilotAnomalyCode.ACCESS_DENIED_WAF.value
                    else:
                        anom = PilotAnomalyCode.LOGGED_OUT.value
                    hreason = f"Manual VNC login required on {bm}: {clean_reason}"
                    self._conn.execute(
                        "UPDATE pilot_config SET "
                        "live_enabled = 0, dry_run = 0, halted = 1, "
                        "halted_code = ?, halted_reason = ?, halted_at = ?, updated_at = ? WHERE id = 1",
                        (anom, sanitize_pilot_text(hreason)[:512], now, now),
                    )
                    self._append_event_tx(
                        "session_relogin_failed_halt",
                        now,
                        {"bookmaker": bm, "code": anom, "reason": clean_reason},
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            return (self._read_session_tx(bm), halt_triggered)

    # ------------------------------------------------------------------
    # Attempt Reservation, Lifecycle, & Crash Recovery
    # ------------------------------------------------------------------

    def _decision_tx(self, key, since, mode, status, reason, now, match, market, legs, attempt=''):
        settings = self.live_policy(), dict(self._conn.execute(
            'SELECT dry_run,live_enabled,halted,allow_unverified_pilot,max_stake_eur,active_hours_enabled FROM pilot_config').fetchone())
        digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        episode = live.episode_id(key, since)
        if status in ("DETECTED", "SKIP") and len(legs) == 2:
            # Confirmation times advance independently. A different price,
            # order, direction or policy is still a separate observation.
            previous = self._conn.execute("""SELECT decision_id,legs FROM pilot_decisions
                WHERE episode_id=? AND attempt_id='' AND mode=? AND status=?
                AND reason=? AND config_hash=?
                AND json_remove(legs,'$[0].confirmed_at','$[1].confirmed_at')
                  = json_remove(?,'$[0].confirmed_at','$[1].confirmed_at')""",
                (episode, mode, status, sanitize_pilot_text(reason), digest, json.dumps(legs))).fetchone()
            if previous:
                merged = json.loads(previous["legs"])
                for old, new in zip(merged, legs, strict=True):
                    if (new.get("confirmed_at") or 0) > (old.get("confirmed_at") or 0):
                        old["confirmed_at"] = new["confirmed_at"]
                self._conn.execute("""UPDATE pilot_decisions SET legs=?,first_at=min(first_at,?),
                    last_at=max(last_at,?),repeats=repeats+1 WHERE decision_id=?""",
                    (json.dumps(merged), now, now, previous["decision_id"]))
                return
        self._conn.execute("""INSERT INTO pilot_decisions
          (episode_id,attempt_id,mode,status,reason,config_hash,first_at,last_at,repeats,match_name,market,books,legs)
          VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?) ON CONFLICT DO UPDATE SET
          first_at=min(first_at,excluded.first_at),last_at=max(last_at,excluded.last_at),repeats=repeats+1""",
          (episode,attempt,mode,status,sanitize_pilot_text(reason),digest,now,now,
           sanitize_pilot_text(match),sanitize_pilot_text(market),
           ','.join(l['bookmaker'] for l in legs),json.dumps(legs)))

    def _history_error(self):
        self._unflushed_errors = getattr(self, '_unflushed_errors', 0) + 1
        try:
            self._conn.execute('INSERT INTO pilot_history_errors VALUES(1,?) ON CONFLICT DO UPDATE SET errors=errors+excluded.errors',
                               (self._unflushed_errors,))
            self._unflushed_errors = 0
        except sqlite3.Error:
            import logging
            logging.getLogger(__name__).error('pilot_history_storage_unavailable')

    def decision(self, *args):
        with self._lock:
            try:
                with self._sync_transaction():
                    self._decision_tx(*args)
            except (sqlite3.Error, PilotUnavailableError, TypeError, ValueError, KeyError):
                self._history_error()

    def record_revalidation(self, rv: Mapping[str, Any]) -> None:
        """Diagnostic only. A delayed refreshing snapshot cannot replace a completed job."""
        key, since, requested = rv.get("opp_key"), rv.get("episode_since"), rv.get("requested_at")
        if not key or since is None or requested is None:
            return
        with self._lock:
            try:
                # A refreshing record can carry the previous generation's legs.
                fields = ("bookmaker", "status", "queue_wait_ms", "collector_roundtrip_ms",
                          "refresh_elapsed_ms", "total_ms", "deduplicated", "detected_updated",
                          "confirmed_at", "selection_confirmed_at", "pilot_confirmed_at", "quote_updated_at",
                          "quote_age_sec", "price")
                legs = []
                if rv["status"] != "refreshing":
                    for leg in rv.get("legs") or ():
                        item = {k: leg[k] for k in fields if k in leg}
                        # Gateway errors can contain exception text. Only expose known codes.
                        error = leg.get("error")
                        if error in ("gateway_deadline_exceeded", "http_timeout", "coalesced_wait_timeout",
                                     "inflight_deadline_exceeded", "cooldown_active", "no_owning_endpoint",
                                     "endpoint_404", "malformed_refresh_result", "selection_ids_require_one_market"):
                            item["error"] = error
                        legs.append(item)
                identity = (live.episode_id(key, since), requested, rv["generation"])
                result = (rv["status"], sanitize_pilot_text(rv.get("reason")),
                          json.dumps(sanitize_pilot_payload(rv.get("timings") or {})),
                          json.dumps(sanitize_pilot_payload(legs)))
                if not legs and rv["status"] != "refreshing":
                    # No pair evidence on worker failure. Only finish an admitted job.
                    cur = self._conn.execute("""UPDATE pilot_revalidations SET status=?,reason=?,timings=?,legs=?
                        WHERE episode_id=? AND requested_at=? AND generation=? AND status='refreshing'""",
                        result + identity)
                else:
                    cur = self._conn.execute("""INSERT INTO pilot_revalidations
                        (episode_id,requested_at,generation,status,reason,timings,legs)
                        VALUES(?,?,?,?,?,?,?) ON CONFLICT(episode_id,requested_at,generation)
                        DO UPDATE SET status=excluded.status,reason=excluded.reason,
                                      timings=excluded.timings,legs=excluded.legs
                        WHERE pilot_revalidations.status='refreshing' AND excluded.status!='refreshing'""",
                        identity + result)
                self._revalidation_writes += cur.rowcount
                if self._revalidation_writes >= _REVALIDATION_PRUNE_INTERVAL:
                    self._conn.execute("DELETE FROM pilot_revalidations WHERE requested_at < ?",
                                       (self._clock() - _REVALIDATION_TTL,))
                    self._conn.execute("""DELETE FROM pilot_revalidations WHERE rowid IN (
                        SELECT rowid FROM pilot_revalidations ORDER BY requested_at DESC,rowid DESC
                        LIMIT -1 OFFSET ?)""", (_REVALIDATION_LIMIT,))
                    self._revalidation_writes = 0
            except (sqlite3.Error, TypeError, ValueError, KeyError):
                self._history_error()

    def finish_decision(self, attempt, legs, op, reason):
        with self._lock:
            try:
                self._conn.execute('UPDATE pilot_decisions SET legs=?,ledger_op_id=?,reason=? WHERE attempt_id=?',
                                   (json.dumps(legs),op,sanitize_pilot_text(reason),attempt))
            except (sqlite3.Error, TypeError, ValueError):
                self._history_error()

    def record_route(self, attempt_id, revision):
        if not isinstance(revision, str) or not re.fullmatch('[a-f0-9]{32}', revision):
            raise ValueError('invalid_revision')
        with self._lock, self._conn:
            self._conn.execute('INSERT INTO pilot_routes VALUES(?,?)', (attempt_id, revision))

    def history(self, *, bookmaker='', match='', status='', reason='', offset=0, include_revalidations=False):
        with self._lock:
            filters, params = [], []
            for col, value in [('d.books',bookmaker),('d.match_name',match),
                               ('coalesce(a.status,d.status)',status),('d.reason',reason)]:
                if value:
                    filters.append('instr(lower('+col+'),lower(?))>0')
                    params.append(value)
            where = ' WHERE '+' AND '.join(filters) if filters else ''
            # Pre-R45 attempts have no decision. Never infer a decision, config or receipt for them.
            rows = self._conn.execute("""WITH timeline AS (
                SELECT * FROM pilot_decisions UNION ALL
                SELECT NULL,NULL,p.attempt_id,p.mode,p.status,p.anomaly_code,NULL,
                       p.started_at,coalesce(p.finished_at,p.started_at),1,p.match_name,p.market,
                       p.leg1_bookmaker||','||p.leg2_bookmaker,
                       json_array(json_object('bookmaker',p.leg1_bookmaker,'planned_cents',p.leg1_stake_cents),
                                  json_object('bookmaker',p.leg2_bookmaker,'planned_cents',p.leg2_stake_cents)),
                       p.leg1_bt_op_id FROM pilot_attempts p WHERE NOT EXISTS
                       (SELECT 1 FROM pilot_decisions x WHERE x.attempt_id=p.attempt_id))
                SELECT d.*,a.execution_id journal_id,a.status result,a.finished_at,r.proxy_revision
                FROM timeline d LEFT JOIN pilot_attempts a ON d.attempt_id=a.attempt_id
                LEFT JOIN pilot_routes r ON r.attempt_id=d.attempt_id""" + where +
                ' ORDER BY d.last_at DESC,d.decision_id DESC,d.attempt_id DESC LIMIT 51 OFFSET ?', (*params,int(offset))).fetchall()
            errors = self._conn.execute('SELECT coalesce(sum(errors),0) FROM pilot_history_errors').fetchone()[0]
            page = [dict(dict(row), legs=json.loads(row['legs'])) for row in rows[:50]]
            for row in page:
                if include_revalidations and row["status"] == "DETECTED":
                    jobs = self._conn.execute("""SELECT requested_at,generation,status,reason,timings,legs
                        FROM pilot_revalidations WHERE episode_id=?
                        ORDER BY requested_at DESC,generation DESC LIMIT 21""", (row["episode_id"],)).fetchall()
                    row["revalidations_more"] = len(jobs) > 20
                    row["revalidations"] = [dict(dict(j), timings=json.loads(j["timings"]), legs=json.loads(j["legs"]))
                                            for j in jobs[:20]]
            return dict(errors=errors + getattr(self, "_unflushed_errors", 0), more=len(rows) > 50, rows=page)

    def live_policy(self):
        with self._lock:
            row = self._conn.execute('SELECT settings FROM pilot_policy WHERE id=1').fetchone()
            return live.validate_policy(json.loads(row[0]))

    def set_live_policy(self, policy):
        live.validate_policy(policy)
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                cfg = self._read_config_tx()
                self._require_idle_tx(cfg)
                if cfg.live_enabled or self.pending_submits():
                    raise PilotConflictError('live_armed', 'Najprv vypni LIVE a vyrieš otvorené podania.')
                self._conn.execute('UPDATE pilot_policy SET settings=? WHERE id=1', (json.dumps(policy),))
                self._append_event_tx('live_policy', self._now(), policy)
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def _ticket_counts(self, ts, exclude=''):
        """Accepted or still unresolved tickets per bookmaker on this Bratislava day, never attempts."""
        return dict(self._conn.execute(
            "SELECT bookmaker,count(*) FROM pilot_submit_intents WHERE submitted_at>=? AND submitted_at<? "
            "AND outcome IS NOT 'REJECTED' AND attempt_id<>? GROUP BY bookmaker",
            (*bratislava_day_bounds(ts), exclude)))

    def _daily_block(self, pair, ts, policy, exclude=''):
        counts = self._ticket_counts(ts, exclude)
        top = PILOT_V2_LIMITS.daily_tickets if self.pilot_policy == PILOT_POLICY_V2 else math.inf
        return next(('daily_limit_reached:' + b for b in pair
                     if counts.get(b, 0) >= min(top, policy['books'][b]['daily'])), '')

    @property
    def pilot_policy(self) -> str:
        """The durable version. Selecting it never arms LIVE and survives a restart."""
        with self._lock:
            return self._conn.execute("SELECT pilot_policy FROM pilot_config WHERE id=1").fetchone()[0]

    def stake_cap_eur(self, mode: str, pair: tuple[str, str]) -> int:
        """Total whole-euro ceiling for sizing. The legacy DRY setting never lowers v2."""
        v2 = self.pilot_policy == PILOT_POLICY_V2
        if mode == "LIVE":
            cap = live.cap(self.live_policy(), pair)
            return min(cap, PILOT_V2_LIMITS.total_cents // 100) if v2 else cap
        if v2:
            return PILOT_V2_LIMITS.total_cents // 100
        return min(self.get_config().max_stake_eur, PILOT_HARD_MAX_STAKE_EUR)

    def has_unmapped_submits(self):
        # Pre-R45 submissions have no direction evidence. Do not infer it from labels.
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM pilot_submit_intents i LEFT JOIN pilot_positions p USING(attempt_id) "
                "WHERE i.outcome IS NOT 'REJECTED' AND p.attempt_id IS NULL LIMIT 1"
            ).fetchone() is not None

    def positions(self, exclude='', ledger=None):
        with self._lock:
            if self.has_unmapped_submits():
                raise PilotConflictError('unmapped_exposure', 'Historický tiket bez identity zápasu.')
            positions = []
            open_legs = {}
            for row in ledger or ():
                key = row['attempt_id'], row['book']
                # A newly visible remainder must not overwrite a hold or share
                # another ticket's identity, even on the current attempt.
                if key in open_legs and any(t.get('open_minor') and t['result'] != 'open'
                                            for t in (open_legs[key], row)):
                    raise PilotConflictError('unmapped_exposure', 'Nejednoznačná väzba otvorených tiketov.')
                open_legs[key] = row
            for attempt, raw, books in self._conn.execute(
                "SELECT p.attempt_id,p.record,group_concat(i.bookmaker) FROM pilot_positions p JOIN pilot_submit_intents i USING(attempt_id) "
                "WHERE i.outcome IS NOT 'REJECTED' AND i.attempt_id<>? GROUP BY p.attempt_id", (exclude,)):
                record = json.loads(raw)
                record['legs'] = [leg for leg in record['legs'] if leg['bookmaker'] in books.split(',')]
                record['op_id'] = attempt
                for leg in record['legs']:
                    ticket = open_legs.pop((attempt,leg['bookmaker']),None)
                    if ticket:
                        leg['open_cents'] = (ticket['hold_cents'] or ticket.get('open_minor')
                                             or ticket['open_cost_cents'] or ticket['accepted_minor'] or 1)
                positions.append(record)
            if any(attempt != exclude for attempt, _ in open_legs):
                raise PilotConflictError('unmapped_exposure', 'Otvorený tiket bez preukázanej identity.')
            return positions

    def set_exposure_limit(self, scope: str, cents: int) -> None:
        if (scope != 'GLOBAL' and scope not in LIVE_CAPABILITIES) or type(cents) is not int or cents % 100:
            raise PilotValidationError('invalid_exposure_limit', 'Invalid exposure limit')
        with self._lock:
            policy = self.live_policy()
            if scope == 'GLOBAL':
                policy['global_eur'] = cents // 100
            else:
                policy['books'][scope]['exposure_eur'] = cents // 100
            self.set_live_policy(policy)

    def pending_submits(self):
        with self._lock:
            return [dict(row) for row in self._conn.execute(
                "SELECT i.*, a.leg1_bt_op_id,COALESCE(r.binding,p.binding) AS binding,"
                "CASE i.phase WHEN 'LEG1' THEN p.leg1_cents ELSE p.leg2_cents END AS approved_cents "
                "FROM pilot_submit_intents i JOIN pilot_attempts a USING(attempt_id) "
                "LEFT JOIN pilot_finance_v1_reservations r ON r.reservation_id=a.attempt_id "
                "LEFT JOIN pilot_finance_v2_reservations p ON p.reservation_id=a.attempt_id "
                "WHERE i.outcome IS NULL"
            )]

    def crash_barriers(self) -> tuple[CrashBarrier, ...]:
        with self._lock:
            return tuple(CrashBarrier(*row) for row in self._conn.execute(
                "SELECT generation,reservation_id,opened_at,resolved_at FROM pilot_finance_v1_crashes "
                "LEFT JOIN pilot_finance_v1_resolutions USING(generation) ORDER BY generation"))

    def _pre_dispatch_attempt_tx(self, barrier, now):
        """Local prerequisites only. The ledger bridge owns the three locked snapshots."""
        cfg = self._read_config_tx()
        self._require_idle_tx(cfg)
        row = self._conn.execute("SELECT * FROM pilot_attempts WHERE attempt_id=?",
                                 (barrier.reservation_id,)).fetchone()
        if (not row or now < barrier.opened_at or cfg.live_enabled or cfg.dry_run
                or row["mode"] != "LIVE" or row["finished_at"] is None or not row["halt_triggered"]
                or row["status"] != "MANUAL_INTERVENTION_REQUIRED" or row["execution_state"] != "PLANNED"
                or row["anomaly_code"] != PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value
                or any(row[k] is not None for k in ("leg1_ticket_id", "leg2_ticket_id", "leg1_bt_ticket_id",
                                                   "leg1_bt_op_id", "leg1_stake_cents", "leg2_stake_cents",
                                                   "total_stake_cents", "guaranteed_net_cents"))
                or self._conn.execute("SELECT 1 FROM pilot_submit_intents WHERE attempt_id=? "
                                      "OR outcome IS NULL OR outcome='AMBIGUOUS_SUBMIT'",
                                      (barrier.reservation_id,)).fetchone()):
            raise PilotConflictError("crash_barrier_open")
        return row

    def overfill_incidents(self) -> tuple[OverfillIncident, ...]:
        with self._lock:
            return tuple(OverfillIncident(*row) for row in self._conn.execute(
                f"SELECT * FROM ({_INCIDENT_HISTORY}) ORDER BY observed_at,leg,accepted_cents,"
                "exposure_upper_cents IS NULL,exposure_upper_cents"))

    def _finance_blockers_tx(self, grant=None):
        db = self._conn
        blockers = []
        if db.execute("SELECT 1 FROM pilot_finance_v1_crashes LEFT JOIN pilot_finance_v1_resolutions "
                      "USING(generation) WHERE resolved_at IS NULL LIMIT 1").fetchone():
            blockers.append("crash_barrier_open")
        if db.execute("SELECT 1 FROM pilot_finance_v1_incidents LIMIT 1").fetchone():
            blockers.append("external_overfill")
        # A finished legacy timeout retains its original outcome even after a
        # manual BT rejection. The engine's exposure_cents(require_active=...)
        # checks that hold before dispatch. Never extend this to a micro attempt,
        # a known observation, a crash or a new one-shot reservation.
        if db.execute("""SELECT 1 FROM pilot_submit_intents i
                LEFT JOIN pilot_attempts a USING(attempt_id)
                LEFT JOIN (SELECT reservation_id FROM pilot_finance_v1_reservations UNION ALL
                           SELECT reservation_id FROM pilot_finance_v2_reservations) r
                    ON r.reservation_id=i.attempt_id
                WHERE i.outcome='AMBIGUOUS_SUBMIT' AND (
                    a.status IS NOT 'MANUAL_INTERVENTION_REQUIRED' OR a.finished_at IS NULL
                    OR a.halt_triggered IS NOT 1 OR i.observed_cents IS NOT NULL
                    OR r.reservation_id IS NOT NULL) LIMIT 1""").fetchone():
            blockers.append("exposure_unknown")
        if self.pilot_policy == PILOT_POLICY_V2:
            if self._unsafe_attempt_tx(exclude="" if grant is None else grant.attempt_id):
                blockers.append("previous_attempt_unresolved")
            if grant is not None and not self._pilot_grant_current_tx(grant):
                blockers.append("approval_mismatch")
            return blockers
        # A repeatable pilot can never be downgraded to a fresh one-shot quota.
        versioned = db.execute("SELECT 1 FROM pilot_finance_v2_reservations LIMIT 1").fetchone()
        if grant is not None and (versioned or getattr(grant, "policy", PILOT_POLICY_LEGACY) != PILOT_POLICY_LEGACY):
            blockers.append("approval_mismatch")
        elif grant is not None:
            p = grant.approval
            row = db.execute("""SELECT r.*,a.leg1_bookmaker,a.leg2_bookmaker FROM pilot_finance_v1_reservations r
                JOIN pilot_attempts a ON a.attempt_id=r.reservation_id
                JOIN pilot_config c ON c.active_attempt_id=r.reservation_id
                WHERE a.mode='LIVE' AND a.status='IN_PROGRESS' AND a.execution_id=?
                AND c.live_enabled=1 AND c.dry_run=0 AND c.halted=0 AND c.allow_unverified_pilot=0""",
                ("pilot-" + grant.attempt_id,)).fetchone()
            if (not row or row["reservation_id"] != grant.attempt_id or row["binding"] != grant.binding
                    or row["approval_id"] != p["approval_id"]
                    or row["one_shot_token_digest"] != p["one_shot_token_digest"]
                    or (row["leg1_bookmaker"], row["leg2_bookmaker"]) != p["pair"]
                    or not p["issued_at"] <= row["reserved_at"] <= self._now() < p["expires_at"]
                    or db.execute("SELECT 1 FROM pilot_finance_v1_reservations WHERE reservation_id<>?",
                                  (grant.attempt_id,)).fetchone()):
                blockers.append("approval_mismatch")
        elif versioned or db.execute("SELECT 1 FROM pilot_finance_v1_reservations LIMIT 1").fetchone():
            blockers.append("one_shot_consumed")
        if is_pilot_env_live_allowed():
            # The deployed process must not reach the legacy simulator path
            # when the master switch is on. L8 must supply a trusted preflight.
            blockers.append("approval_invalid")
        return blockers

    def _pilot_grant_current_tx(self, grant):
        """Match the stored authorization byte for byte, not merely its identifier."""
        if getattr(grant, "policy", None) != PILOT_POLICY_V2:
            return False
        row = self._conn.execute("""SELECT p.*,a.leg1_bookmaker,a.leg2_bookmaker FROM pilot_finance_v2_reservations p
            JOIN pilot_attempts a ON a.attempt_id=p.reservation_id
            JOIN pilot_config c ON c.active_attempt_id=p.reservation_id
            WHERE p.reservation_id=? AND a.mode='LIVE' AND a.status='IN_PROGRESS' AND a.execution_id=?
            AND c.live_enabled=1 AND c.dry_run=0 AND c.halted=0 AND c.allow_unverified_pilot=0""",
            (grant.attempt_id, "pilot-" + grant.attempt_id)).fetchone()
        return bool(row and row["binding"] == grant.binding and row["authorization"] == grant.raw
                    and (row["leg1_bookmaker"], row["leg2_bookmaker"]) == grant.pair
                    and row["reserved_at"] <= self._now() < row["expires_at"])

    def _unsafe_attempt_tx(self, *, only=None, exclude=""):
        """Any LIVE attempt whose end does not prove what happened to both intents.

        A resolved crash generation is the only other proof. NULL never means safe.
        """
        none = "({0}.intent_id IS NULL OR ({0}.outcome='REJECTED' AND {0}.observed_cents IS NULL))"
        full = "({0}.outcome='ACCEPTED' AND {0}.observed_cents={0}.cents)"
        return self._conn.execute(f"""SELECT 1 FROM pilot_attempts a
            LEFT JOIN pilot_finance_v1_reservations r ON r.reservation_id=a.attempt_id
            LEFT JOIN pilot_finance_v2_reservations p ON p.reservation_id=a.attempt_id
            LEFT JOIN pilot_finance_v1_crashes c ON c.reservation_id=a.attempt_id
            LEFT JOIN pilot_finance_v1_resolutions z ON z.generation=c.generation
            LEFT JOIN pilot_submit_intents x ON x.attempt_id=a.attempt_id AND x.phase='LEG1'
            LEFT JOIN pilot_submit_intents y ON y.attempt_id=a.attempt_id AND y.phase='LEG2'
            WHERE a.mode='LIVE' AND a.attempt_id<>? AND a.attempt_id=COALESCE(?,a.attempt_id)
            AND z.generation IS NULL AND COALESCE(
                (r.reservation_id IS NULL AND p.reservation_id IS NULL
                 AND a.status NOT IN ('IN_PROGRESS','MANUAL_INTERVENTION_REQUIRED'))
                OR (a.status='HEDGED' AND {full.format("x")} AND {full.format("y")})
                OR (a.status='STORNO_CONFIRMED' AND x.outcome IN ('ACCEPTED','PARTIAL_ACCEPT')
                    AND x.observed_cents<=x.cents AND {none.format("y")})
                OR (a.status IN ('ABORTED','FAILED') AND {none.format("x")} AND {none.format("y")}),
            0)=0 LIMIT 1""", (exclude, only)).fetchone() is not None

    def _require_pilot_tx(self, pair, now):
        """Admission of the next repeatable attempt: armed, idle and nothing left uncertain."""
        cfg = self._read_config_tx()
        if self.pilot_policy != PILOT_POLICY_V2:
            raise PilotConflictError("approval_mismatch")
        if cfg.halted:
            raise PilotConflictError("pilot_halted", "Pilot is halted", reasons=["halted"])
        self._require_idle_tx(cfg)
        if blockers := self._finance_blockers_tx():
            raise PilotConflictError(blockers[0])
        if (not is_pilot_env_live_allowed(self._env) or not cfg.live_enabled
                or cfg.dry_run or cfg.allow_unverified_pilot):
            raise PilotConflictError("approval_invalid")
        if self.pending_submits():
            raise PilotConflictError("pending_submit")
        if block := self._daily_block(pair, now, self.live_policy()):
            raise PilotConflictError(block)

    def _reserve_pilot_tx(self, grant, admission, now, evidence):
        """Store the attempt and its exact authorization in the caller's transaction."""
        key = grant.opportunity_hash
        if admission["mode"] != "LIVE" or admission["attempt_id"] != grant.attempt_id:
            raise PilotConflictError("approval_mismatch")
        if self._conn.execute("SELECT 1 FROM pilot_submit_intents WHERE opportunity_hash=?", (key,)).fetchone():
            raise PilotConflictError("duplicate_submit")
        self._reserve_attempt_tx(**dict(admission, started_at=now))
        reserved_at = self._now()
        if (not now <= reserved_at < grant.expires_at
                or bratislava_day_bounds(now) != bratislava_day_bounds(reserved_at)):
            raise PilotConflictError("approval_expired")
        receipt = PilotReservation(grant.attempt_id, grant.binding, grant.stakes_cents, sum(grant.costs),
                                   reserved_at, grant.expires_at)
        self._conn.execute("INSERT INTO pilot_finance_v2_reservations VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (receipt.reservation_id, key, *receipt.stakes_cents, receipt.cost_cents,
                            reserved_at, receipt.expires_at, receipt.binding, grant.policy, grant.raw))
        self._append_event_tx("pilot_v2_reserved", reserved_at, evidence)
        return receipt

    def pilot_reservation(self, attempt_id) -> PilotReservation | None:
        """Read after a lost response. A found row never authorizes a second reservation."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM pilot_finance_v2_reservations WHERE reservation_id=?",
                                     (attempt_id,)).fetchone()
        return row and PilotReservation(row["reservation_id"], row["binding"], (row["leg1_cents"], row["leg2_cents"]),
                                        row["cost_cents"], row["reserved_at"], row["expires_at"])

    def _incident_tx(self, claim, accepted, now, *, upper=None):
        """Record a financial fact without resolving it as an ordinary acceptance."""
        aid = claim["attempt_id"]
        # All callers hold the SQLite writer. NULL dominates every finite
        # bound; exact or weaker replays cannot replace or multiply evidence.
        key = (claim["intent_id"], accepted)
        prior = self._conn.execute(
            f"SELECT exposure_upper_cents FROM ({_INCIDENT_HISTORY}) WHERE intent_id=? AND accepted_cents=?",
            key).fetchall()
        stronger = all(bound is not None and (upper is None or upper > bound) for (bound,) in prior)
        if not prior:
            self._conn.execute("INSERT INTO pilot_finance_v1_incidents VALUES(?,?,?,?,?,?,?)",
                               (aid, claim["intent_id"], 1 if claim["phase"] == "LEG1" else 2,
                                claim["cents"], accepted, upper, now))
        elif stronger:
            self._conn.execute("INSERT INTO pilot_finance_v1_incident_bounds VALUES(?,?,?,?)",
                               (*key, upper, now))
        if stronger:
            self._append_event_tx("external_overfill", now, {"phase": claim["phase"]})
        if not self._read_config_tx().halted:
            self._write_halt_tx(PilotAnomalyCode.UNCERTAIN.value, "external_overfill", now, aid)

    def submit_block(self, opportunity_id, exposure, stakes, *, phase="LEG1", grant=None):
        if not isinstance(opportunity_id, str) or not opportunity_id.strip():
            return "missing_opportunity_id"
        key = hashlib.sha256(opportunity_id.strip().encode()).hexdigest()
        with self._lock:
            if blockers := self._finance_blockers_tx(grant):
                return blockers[0]
            if self._conn.execute("SELECT 1 FROM pilot_submit_intents WHERE opportunity_hash=? AND phase=?",
                                  (key, phase)).fetchone():
                return "duplicate_submit"
            if self._conn.execute("SELECT 1 FROM pilot_submit_intents WHERE outcome IS NULL").fetchone():
                return "pending_submit"
            return self.exposure_block(exposure, stakes, grant=grant)

    def exposure_block(self, exposure, stakes, *, grant=None):
        # Also used after claim: the active attempt's own intent is not a duplicate.
        with self._lock:
            if blockers := self._finance_blockers_tx(grant):
                return blockers[0]
        policy = self.live_policy()
        limits = {b: r['exposure_eur'] * 100 for b, r in policy['books'].items()}
        limits['GLOBAL'] = policy['global_eur'] * 100
        if (not isinstance(exposure, Mapping) or not isinstance(stakes, Mapping)
                or exposure.keys() != LIVE_CAPABILITIES.keys() or not stakes or not stakes.keys() <= exposure.keys()
                or any(type(c) is not int or c < 0 for c in exposure.values())
                or any(type(c) is not int or c <= 0 for c in stakes.values())):
            return "invalid_exposure"
        total = {b: exposure[b] + stakes.get(b, 0) for b in exposure}
        total["GLOBAL"] = sum(total.values())
        for scope, amount in total.items():
            if amount > limits[scope]:
                return "exposure_limit:" + scope
        return ""

    def claim_submit(self, attempt_id, opportunity_id, phase, intent_id, cents, submitted_at,
                     *, grant=None, check_finance=None):
        """One irrevocable dispatch claim. Only the single active pilot can acquire it."""
        key = hashlib.sha256(opportunity_id.strip().encode()).hexdigest()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if blockers := self._finance_blockers_tx(grant):
                    raise PilotConflictError(blockers[0])
                if self.pilot_policy == PILOT_POLICY_V2:
                    if (grant is None or phase not in ("LEG1", "LEG2") or type(cents) is not int
                            or cents != grant.stakes_cents[phase == "LEG2"] or key != grant.opportunity_hash):
                        raise PilotConflictError("approval_mismatch")
                if grant is not None:
                    if (attempt_id != grant.attempt_id or (self.pilot_policy != PILOT_POLICY_V2 and cents != 100)
                            or intent_id != f"pilot-{attempt_id}:{phase}" or check_finance is None):
                        raise PilotConflictError("approval_mismatch")
                    check_finance()
                cfg = self._read_config_tx()
                attempt = self._conn.execute(
                    "SELECT * FROM pilot_attempts WHERE attempt_id=? AND mode='LIVE' AND status='IN_PROGRESS'",
                    (attempt_id,),
                ).fetchone()
                policy = self.live_policy()
                if attempt and not live.valid_pair((attempt['leg1_bookmaker'], attempt['leg2_bookmaker']), 'LIVE'):
                    raise PilotConflictError('submit_blocked', 'Locked first leg')
                cap = live.cap(policy, (attempt['leg1_bookmaker'], attempt['leg2_bookmaker'])) if attempt else 0
                if self.pilot_policy == PILOT_POLICY_V2:
                    cap = min(cap, PILOT_V2_LIMITS.total_cents // 100)
                if (cfg.halted or cfg.dry_run or not cfg.live_enabled or cfg.active_attempt_id != attempt_id
                        or not attempt or not is_pilot_env_live_allowed(self._env)
                        or phase not in ("LEG1", "LEG2") or type(cents) is not int or cents % 100
                        or not 100 <= cents < cap * 100 or not opportunity_id.strip()
                        or self.pending_submits()):
                    raise PilotConflictError("submit_blocked", "Inactive or unresolved pilot")
                if phase == "LEG2" and not self._conn.execute(
                    "SELECT 1 FROM pilot_submit_intents WHERE attempt_id=? AND phase='LEG1' AND outcome='ACCEPTED' "
                    "AND opportunity_hash=? AND cents+?<=?", (attempt_id, key, cents, cap * 100)
                ).fetchone():
                    raise PilotConflictError("submit_blocked", "No protected first leg")
                book = attempt[phase.lower() + "_bookmaker"]
                if self._daily_block((book,), submitted_at, policy):
                    raise PilotConflictError('daily_limit_reached', 'Denný limit stávkovej kancelárie.')
                if not LIVE_CAPABILITIES[book].live_adapter_unlocked:
                    raise PilotConflictError("submit_blocked", "Locked adapter")
                self._conn.execute(
                    "INSERT INTO pilot_submit_intents VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                    (attempt_id, phase, key, intent_id, book, cents, submitted_at),
                )
                self._append_event_tx("submit_claimed", self._now(), {"attempt_id": attempt_id, "phase": phase})
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def observe_submit(self, attempt_id, phase, cents, timeline=()):
        """Charge the actual browser press day, including hedges crossing midnight."""
        presses = [e.get("at") for e in timeline if e.get("kind") == "submit_press"]
        pressed = presses[0] if presses else None
        invalid = bool(presses) and (len(presses) != 1 or type(pressed) not in (int, float)
                                     or not 0 < pressed <= self._now())
        if invalid:
            pressed = None
        if cents is None and pressed is None and not invalid:
            return
        if cents is not None and (type(cents) is not int or cents <= 0):
            raise ValueError("Invalid observed submit amount")
        # isolation_level=None: the connection context alone is not a transaction.
        with self._sync_transaction():
            updated = self._conn.execute(
                "UPDATE pilot_submit_intents SET observed_cents=coalesce(max(coalesce(observed_cents,0),?),observed_cents), "
                "submitted_at=max(submitted_at,coalesce(?,submitted_at)) "
                "WHERE attempt_id=? AND phase=? AND outcome IS NULL", (cents, pressed, attempt_id, phase),
            )
            if updated.rowcount != 1:
                raise PilotConflictError("submit_conflict", "Missing or resolved submit intent")
            claim = self._conn.execute("SELECT * FROM pilot_submit_intents WHERE attempt_id=? AND phase=?",
                                       (attempt_id, phase)).fetchone()
            if cents is not None and cents > claim["cents"]:
                self._incident_tx(claim, cents, self._now(), upper=claim["observed_cents"])
            if invalid and not self._read_config_tx().halted:
                self._write_halt_tx(PilotAnomalyCode.UNCERTAIN.value, "receipt_time_invalid", self._now(), attempt_id)
        if invalid:
            raise ValueError("Invalid press timestamp")

    def resolve_submit(self, attempt_id, phase, outcome):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                claim = self._conn.execute("SELECT * FROM pilot_submit_intents "
                                           "WHERE attempt_id=? AND phase=? AND outcome IS NULL",
                                           (attempt_id, phase)).fetchone()
                if claim is None:
                    raise PilotConflictError("submit_conflict", "Missing or resolved submit intent")
                if type(outcome) is OverfillIncident:
                    inc = outcome
                    if (inc.schema != "overfill_incident/v1" or inc.reservation_id != attempt_id
                            or inc.intent_id != claim["intent_id"] or type(inc.leg) is not int
                            or inc.leg != (1 if phase == "LEG1" else 2)
                            or type(inc.approved_cents) is not int or inc.approved_cents != claim["cents"]
                            or type(inc.accepted_cents) is not int or inc.accepted_cents <= claim["cents"]
                            or type(inc.observed_at) not in (int, float)
                            or not 0 < inc.observed_at <= self._now()
                            or (inc.exposure_upper_cents is not None
                                and (type(inc.exposure_upper_cents) is not int
                                     or inc.exposure_upper_cents < inc.accepted_cents))):
                        raise PilotConflictError("schema_invalid")
                    self._incident_tx(claim, inc.accepted_cents, inc.observed_at, upper=inc.exposure_upper_cents)
                    self._conn.execute("UPDATE pilot_submit_intents SET observed_cents=max(coalesce(observed_cents,0),?) "
                                       "WHERE intent_id=?", (inc.accepted_cents, inc.intent_id))
                    outcome = "AMBIGUOUS_SUBMIT"
                elif (claim["observed_cents"] or 0) > claim["cents"]:
                    self._incident_tx(claim, claim["observed_cents"], self._now(), upper=claim["observed_cents"])
                    outcome = "AMBIGUOUS_SUBMIT"
                if outcome == "AMBIGUOUS_SUBMIT" and not self._read_config_tx().halted:
                    self._write_halt_tx(PilotAnomalyCode.UNCERTAIN.value, "exposure_unknown", self._now(), attempt_id)
                updated = self._conn.execute(
                    # The trusted click can cross midnight after the press marker. Single-flight
                    # prevents a new admission until resolution. Charge the later day, including recovery.
                    "UPDATE pilot_submit_intents SET outcome=?, submitted_at=max(submitted_at,?) "
                    "WHERE attempt_id=? AND phase=? AND outcome IS NULL",
                    (outcome, self._now(), attempt_id, phase),
                )
                if updated.rowcount != 1:
                    raise PilotConflictError("submit_conflict", "Missing or resolved submit intent")
                self._append_event_tx("submit_resolved", self._now(), {
                    "attempt_id": attempt_id, "phase": phase, "outcome": outcome,
                })
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def _require_one_shot_tx(self, pair, ts, *, armed=False):
        """Preserve OFF and quota vetoes before examining the old financial facts."""
        cfg = self._read_config_tx()
        if blockers := self._finance_blockers_tx():
            raise PilotConflictError(blockers[0])
        if (is_pilot_env_live_allowed(self._env) != armed or cfg.live_enabled != armed
                or cfg.dry_run or cfg.allow_unverified_pilot):
            raise PilotConflictError("approval_invalid")
        if cfg.halted:
            raise PilotConflictError("pilot_halted", "Pilot is halted", reasons=["halted"])
        self._require_idle_tx(cfg)
        start, _ = bratislava_day_bounds(ts)
        # A rejection can cross midnight after the reservation. Count the
        # actual charge day too, regardless of outcome.
        if self._conn.execute("""SELECT 1 FROM pilot_submit_intents WHERE
                outcome IS NULL OR outcome='AMBIGUOUS_SUBMIT'
                OR (submitted_at>=? AND bookmaker IN (?,?)) LIMIT 1""", (start, *pair)).fetchone():
            raise PilotConflictError("one_shot_consumed")
        if self._conn.execute("""SELECT 1 FROM pilot_attempts WHERE mode='LIVE'
                AND (status IN ('IN_PROGRESS','MANUAL_INTERVENTION_REQUIRED')
                OR (started_at>=? AND
                    (leg1_bookmaker IN (?,?) OR leg2_bookmaker IN (?,?)))) LIMIT 1""",
                (start, *pair, *pair)).fetchone():
            raise PilotConflictError("one_shot_consumed")

    @staticmethod
    def _require_policy_tx(cfg, expected):
        """Bind the caller's snapshot to this transaction; None leaves the version unchecked."""
        if expected is not None and expected != cfg.pilot_policy:
            raise PilotConflictError("pilot_policy_changed", "Verzia pilota sa medzitým zmenila.")

    def reserve_attempt(
        self,
        *,
        attempt_id: str,
        execution_id: str,
        mode: str,  # "LIVE" | "DRY_RUN"
        started_at: float,
        match_name: str,
        sport: str,
        market: str,
        unverified_pilot_override: bool,
        audit_dir: str | None = None,
        require_mode_armed: bool = False,
        enforce_active_hours: bool = False,
        pair: tuple[str, str] = PILOT_BOOKMAKERS,
        position=None, expected_policy=None, decision=None,
        allow_single_dry_run_when_off: bool = False,
        expected_pilot_policy: str | None = None,
    ) -> None:
        """Atomically acquire single-attempt lock and enforce DST-safe bookmaker limits for LIVE mode."""
        with self._sync_transaction():
            self._require_policy_tx(self._read_config_tx(), expected_pilot_policy)
            if mode == "LIVE" and self.pilot_policy == PILOT_POLICY_V2:
                raise PilotConflictError("approval_required")
            self._reserve_attempt_tx(attempt_id=attempt_id, execution_id=execution_id, mode=mode,
                                     started_at=started_at, match_name=match_name, sport=sport, market=market,
                                     unverified_pilot_override=unverified_pilot_override, audit_dir=audit_dir,
                                     require_mode_armed=require_mode_armed, enforce_active_hours=enforce_active_hours,
                                     pair=pair, position=position, expected_policy=expected_policy, decision=decision,
                                     allow_single_dry_run_when_off=allow_single_dry_run_when_off,
                                     expected_pilot_policy=expected_pilot_policy)

    def _reserve_attempt_tx(self, *, attempt_id, execution_id, mode, started_at, match_name, sport, market,
                            unverified_pilot_override, pair, audit_dir=None, require_mode_armed=False,
                            enforce_active_hours=False, position=None, expected_policy=None, decision=None,
                            allow_single_dry_run_when_off=False, expected_pilot_policy=None):
        """Shared attempt admission. Only the ledger bridge can consume a one-shot approval."""
        cfg = self._read_config_tx()
        self._require_policy_tx(cfg, expected_pilot_policy)
        # A v2 rehearsal follows the same leg order as plan_live_legs, not the canonical DRY list.
        if not live.valid_pair(pair, "LIVE" if cfg.pilot_policy == PILOT_POLICY_V2 else mode):
            raise PilotValidationError("invalid_pair", "Unsupported pilot pair for this mode")
        if mode not in ("LIVE", "DRY_RUN"):
            raise PilotValidationError("invalid_field", f"Invalid attempt mode: {mode!r}")
        single_dry = allow_single_dry_run_when_off is True
        ts = require_finite_ts(started_at, "started_at")
        bdate = bratislava_local_dt(ts).strftime("%Y-%m-%d")

        if mode == "LIVE" and (blockers := self._finance_blockers_tx()):
            raise PilotConflictError(blockers[0])
        if cfg.halted:
            raise PilotConflictError("pilot_halted", "Pilot is halted", reasons=["halted"])
        self._require_idle_tx(cfg)
        if single_dry:
            if mode != "DRY_RUN":
                raise PilotConflictError("single_dry_run_requires_dry_mode", "Single dry-run requires mode=DRY_RUN")
            if is_pilot_env_live_allowed(self._env):
                raise PilotConflictError("single_dry_run_requires_hard_dry", "Single dry-run requires PHASE_B_LIVE_EXECUTION=0")
            if cfg.live_enabled:
                raise PilotConflictError("single_dry_run_blocked_in_live", "Single dry-run is blocked when live_enabled=1")
        if mode == "DRY_RUN" and is_dry_only_pair(pair):
            if (not single_dry and not cfg.dry_run) or cfg.live_enabled or is_pilot_env_live_allowed(self._env):
                raise PilotConflictError("pilot_not_dry_run", f"{pair[0]} x {pair[1]} requires dry-only mode")
        if single_dry or is_dry_only_pair(pair):
            for bk in pair:
                session = self._read_session_tx(bk)
                if (not session.logged_in or session.status != PilotSessionStatus.LOGGED_IN
                        or session.needs_attention or session.auto_login_hold or session.checked_at is None
                        or not -60 <= ts - session.checked_at <= self.max_session_age_sec):
                    raise PilotConflictError("session_not_logged_in", f"Unconfirmed session: {bk}")
        must_enforce_active_hours = (
            enforce_active_hours
            or mode == "LIVE"
            or is_pilot_env_live_allowed(self._env)
            or cfg.live_enabled
        )
        if cfg.pilot_policy == PILOT_POLICY_V2 or (must_enforce_active_hours and cfg.active_hours_enabled):
            ah = self._active_hours_state_tx(cfg, ts)
            if not ah["in_window"]:
                raise PilotPreconditionError(
                    PILOT_ACTIVE_HOURS_SKIP_REASON,
                    f"Mimo aktívnych hodín ({ah['window_label']} {PILOT_TIMEZONE})",
                    reasons=[PILOT_ACTIVE_HOURS_SKIP_REASON],
                    extra={"active_hours": ah},
                )
        if mode == "LIVE":
            if require_mode_armed and not cfg.live_enabled:
                raise PilotConflictError("pilot_not_live", "Pilot live mode is not enabled")
            policy = self.live_policy()
            reason = self._daily_block(pair, ts, policy)
            if not live.cap(policy, pair) or (expected_policy is not None and policy != expected_policy):
                reason = 'live_policy_changed_or_disabled'
            if position is not None:
                reason = reason or live.risk_reason(position, self.positions())
            if reason:
                raise PilotPreconditionError(reason, reason, reasons=[reason])
            if position is not None:
                self._conn.execute('INSERT INTO pilot_positions VALUES(?,?)', (attempt_id,json.dumps(position)))
        else:
            if require_mode_armed and not cfg.dry_run and not single_dry:
                raise PilotConflictError("pilot_not_dry_run", "Pilot dry_run mode is not enabled")
            if cfg.pilot_policy == PILOT_POLICY_V2:
                # Rehearse the same hard ceilings. Unknown costs stay unknown and grant nothing.
                stakes = tuple(leg.get("planned_cents") for leg in decision[2]) if decision else ()
                try:
                    live.check_pilot_stakes(stakes, (0, 0))
                except live.NetVeto as exc:
                    raise PilotPreconditionError(exc.reason_code, reasons=[exc.reason_code]) from None

        self._conn.execute(
            "INSERT INTO pilot_attempts("
            "attempt_id, execution_id, mode, status, execution_state, started_at, finished_at, "
            "bratislava_date, match_name, sport, market, leg1_bookmaker, leg2_bookmaker, "
            "unverified_pilot_override, anomaly_code, halt_triggered, counts_toward_daily_cap, "
            "reason, audit_dir, meta_json"
            ") VALUES (?, ?, ?, 'IN_PROGRESS', 'PLANNED', ?, NULL, ?, ?, ?, ?, ?, ?, ?, 'none', 0, ?, '', ?, '{}')",
            (
                attempt_id,
                execution_id,
                mode,
                ts,
                bdate,
                sanitize_pilot_text(match_name),
                sanitize_pilot_text(sport),
                sanitize_pilot_text(market),
                *pair,
                int(bool(unverified_pilot_override)),
                1 if mode == "LIVE" else 0,
                audit_dir,
            ),
        )
        if decision:
            key, since, legs = decision
            self._decision_tx(key, since, mode, 'ATTEMPT', '', ts, match_name, market, legs, attempt_id)
        self._conn.execute(
            "UPDATE pilot_config SET active_attempt_id = ?, updated_at = ? WHERE id = 1",
            (attempt_id, ts),
        )

    def _active_attempt_tx(self, attempt_id: str) -> sqlite3.Row:
        """Only the current IN_PROGRESS reservation may change its evidence.

        Called under BEGIN IMMEDIATE.  A late callback must not rewrite a
        terminal record (especially recovery) or release a newer reservation.
        """
        row = self._conn.execute(
            "SELECT a.mode, a.leg1_ticket_id, a.leg2_ticket_id, c.halted "
            "FROM pilot_attempts AS a JOIN pilot_config AS c "
            "ON c.id = 1 AND c.active_attempt_id = a.attempt_id "
            "WHERE a.attempt_id = ? AND a.status = 'IN_PROGRESS'",
            (attempt_id,),
        ).fetchone()
        if row is None:
            raise PilotConflictError("attempt_not_active", "Pilot attempt is no longer active")
        return row

    def latch_attempt_halt(
        self, attempt_id: str, *, code: PilotAnomalyCode, reason: str, now_ts: float,
    ) -> None:
        """Stop the owner before optional I/O; no duplicate event or status rebuild."""
        now = self._now(now_ts)
        clean_reason = sanitize_pilot_text((reason or code.value).strip())[:512]
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                active = self._active_attempt_tx(attempt_id)
                if not active["halted"]:
                    self._write_halt_tx(code.value, clean_reason, now, attempt_id)
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def update_attempt_leg1(
        self,
        attempt_id: str,
        *,
        execution_state: str,
        leg1_ticket_id: str | None = None,
        leg1_bt_op_id: str | None = None,
        leg1_bt_ticket_id: str | None = None,
        leg1_stake_cents: int | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._active_attempt_tx(attempt_id)
                self._conn.execute(
                    "UPDATE pilot_attempts SET "
                    "execution_state = ?, "
                    "leg1_ticket_id = COALESCE(?, leg1_ticket_id), "
                    "leg1_bt_op_id = COALESCE(?, leg1_bt_op_id), "
                    "leg1_bt_ticket_id = COALESCE(?, leg1_bt_ticket_id), "
                    "leg1_stake_cents = COALESCE(?, leg1_stake_cents) "
                    "WHERE attempt_id = ?",
                    (
                        execution_state,
                        leg1_ticket_id,
                        leg1_bt_op_id,
                        leg1_bt_ticket_id,
                        leg1_stake_cents,
                        attempt_id,
                    ),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def finalize_attempt(
        self,
        attempt_id: str,
        *,
        status: PilotAttemptStatus,
        execution_state: str | None,
        finished_at: float,
        counts_toward_daily_cap: bool,
        leg1_ticket_id: str | None = None,
        leg2_ticket_id: str | None = None,
        leg1_stake_cents: int | None = None,
        leg2_stake_cents: int | None = None,
        total_stake_cents: int | None = None,
        guaranteed_net_cents: int | None = None,
        anomaly_code: PilotAnomalyCode = PilotAnomalyCode.NONE,
        halt_triggered: bool = False,
        reason: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        ts = require_finite_ts(finished_at, "finished_at")
        if status == PilotAttemptStatus.IN_PROGRESS:
            raise PilotValidationError("invalid_field", "Cannot finalize an IN_PROGRESS attempt")
        if status == PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED or anomaly_code in CRITICAL_HALT_ANOMALIES:
            halt_triggered = True
        if halt_triggered and anomaly_code == PilotAnomalyCode.NONE:
            anomaly_code = (
                PilotAnomalyCode.UNCERTAIN if status == PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED
                else PilotAnomalyCode.UNHANDLED_EXCEPTION
            )
        clean_meta = json.dumps(sanitize_pilot_payload(dict(meta or {})), ensure_ascii=False, sort_keys=True)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                active = self._active_attempt_tx(attempt_id)
                # The engine releases the slot on a dual-proof refund, not
                # on a late error when there is already a recorded ticket.
                has_ticket = any(tid is not None for tid in (
                    active["leg1_ticket_id"], active["leg2_ticket_id"], leg1_ticket_id, leg2_ticket_id,
                ))
                count_live = active["mode"] == "LIVE" and (
                    bool(counts_toward_daily_cap)
                    or status in (PilotAttemptStatus.HEDGED, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                    or (has_ticket and status != PilotAttemptStatus.STORNO_CONFIRMED)
                )
                # Never publish an unlocked, armed config while recording a
                # halt.  Most callers have already latched it; preserve that
                # first reason, including a concurrent operator STOP.
                if halt_triggered and not active["halted"]:
                    clean_reason = sanitize_pilot_text(reason or anomaly_code.value)[:512]
                    self._write_halt_tx(anomaly_code.value, clean_reason, ts, attempt_id)
                self._conn.execute(
                    "UPDATE pilot_attempts SET "
                    "status = ?, execution_state = ?, finished_at = ?, "
                    "leg1_ticket_id = COALESCE(?, leg1_ticket_id), "
                    "leg2_ticket_id = COALESCE(?, leg2_ticket_id), "
                    "leg1_stake_cents = COALESCE(?, leg1_stake_cents), "
                    "leg2_stake_cents = COALESCE(?, leg2_stake_cents), "
                    "total_stake_cents = COALESCE(?, total_stake_cents), "
                    "guaranteed_net_cents = COALESCE(?, guaranteed_net_cents), "
                    "anomaly_code = ?, halt_triggered = ?, counts_toward_daily_cap = ?, "
                    "reason = ?, meta_json = ? "
                    "WHERE attempt_id = ?",
                    (
                        status.value,
                        execution_state,
                        ts,
                        leg1_ticket_id,
                        leg2_ticket_id,
                        leg1_stake_cents,
                        leg2_stake_cents,
                        total_stake_cents,
                        guaranteed_net_cents,
                        anomaly_code.value,
                        int(bool(halt_triggered)),
                        int(count_live),
                        sanitize_pilot_text(reason)[:512],
                        clean_meta,
                        attempt_id,
                    ),
                )
                self._conn.execute(
                    "UPDATE pilot_config SET active_attempt_id = NULL, updated_at = ? "
                    "WHERE id = 1 AND active_attempt_id = ?",
                    (ts, attempt_id),
                )
                if self._conn.execute("SELECT 1 FROM pilot_finance_v1_reservations WHERE reservation_id=?",
                                      (attempt_id,)).fetchone():
                    self._conn.execute("UPDATE pilot_config SET live_enabled=0,dry_run=0 WHERE id=1")
                elif self._conn.execute("SELECT 1 FROM pilot_finance_v2_reservations WHERE reservation_id=?",
                                        (attempt_id,)).fetchone():
                    # Only a proven terminal end keeps the pilot armed for the next plan.
                    if self._unsafe_attempt_tx(only=attempt_id) and not self._read_config_tx().halted:
                        self._write_halt_tx(PilotAnomalyCode.UNCERTAIN.value, "previous_attempt_unresolved",
                                            ts, attempt_id)
                    elif status == PilotAttemptStatus.FAILED:
                        self._conn.execute("UPDATE pilot_config SET live_enabled=0,dry_run=0 WHERE id=1")
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def recover_crashed_in_flight(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Detect & recover any ``IN_PROGRESS`` attempt left behind by a hard crash.

        - Any crashed ``LIVE`` attempt immediately transitions to ``MANUAL_INTERVENTION_REQUIRED``
          and latches circuit-breaker HALT (``crash_recovery_uncertain``) with 0 retries.
        - Any crashed ``DRY_RUN`` attempt transitions cleanly to ``ABORTED`` and clears active lock.
        """
        with self._lock:
            now = self._now(now_ts)
            recovered: list[dict[str, Any]] = []
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT * FROM pilot_attempts WHERE status = 'IN_PROGRESS' ORDER BY started_at ASC"
                ).fetchall()
                for row in rows:
                    aid = str(row["attempt_id"])
                    mode = str(row["mode"])
                    if mode == "LIVE":
                        self._conn.execute("INSERT INTO pilot_finance_v1_crashes(reservation_id,opened_at) VALUES(?,?)",
                                           (aid, max(row["started_at"], now)))
                        self._conn.execute(
                            "UPDATE pilot_attempts SET "
                            "status = 'MANUAL_INTERVENTION_REQUIRED', finished_at = ?, "
                            "anomaly_code = ?, halt_triggered = 1, counts_toward_daily_cap = 1, "
                            "reason = 'process_crash_in_flight_recovered' WHERE attempt_id = ?",
                            (now, PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value, aid),
                        )
                        self._conn.execute(
                            "UPDATE pilot_config SET "
                            "live_enabled = 0, dry_run = 0, halted = 1, "
                            "halted_code = ?, halted_reason = ?, halted_at = ?, halted_attempt_id = ?, "
                            "active_attempt_id = NULL, updated_at = ? WHERE id = 1",
                            (
                                PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value,
                                f"Recovered crashed in-flight LIVE attempt {aid}; manual check required",
                                now,
                                aid,
                                now,
                            ),
                        )
                        self._append_event_tx("crash_recovery_halt", now, {"attempt_id": aid})
                        recovered.append({"attempt_id": aid, "mode": mode, "halted": True})
                    else:
                        self._conn.execute(
                            "UPDATE pilot_attempts SET "
                            "status = 'ABORTED', finished_at = ?, counts_toward_daily_cap = 0, "
                            "reason = 'dry_run_interrupted_by_restart' WHERE attempt_id = ?",
                            (now, aid),
                        )
                        self._conn.execute(
                            "UPDATE pilot_config SET active_attempt_id = NULL, updated_at = ? "
                            "WHERE id = 1 AND active_attempt_id = ?",
                            (now, aid),
                        )
                        recovered.append({"attempt_id": aid, "mode": mode, "halted": False})

                # Never release an unidentified owner. A dangling LIVE pointer
                # cannot establish that the last financial write completed.
                cfg = self._read_config_tx()
                if cfg.active_attempt_id is not None:
                    owner = self._conn.execute(
                        "SELECT mode FROM pilot_attempts WHERE attempt_id = ?",
                        (cfg.active_attempt_id,),
                    ).fetchone()
                    if owner is None or owner["mode"] == "LIVE":
                        raise PilotUnavailableError("crash_barrier_open", "Unresolved reservation owner")
                    self._conn.execute(
                        "UPDATE pilot_config SET active_attempt_id = NULL, updated_at = ? WHERE id = 1",
                        (now,),
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            return recovered

    def get_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pilot_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def _read_recent_skips_tx(self, *, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT skipped_at, opportunity_key, match_name, sport, market, roi_pct, mode, "
            "reason_code, reason_label_sk, detail FROM pilot_skips "
            "ORDER BY skipped_at DESC, seq DESC LIMIT ?",
            (max(1, min(int(limit), 10)),),
        ).fetchall()
        return [
            {
                "skipped_at": float(r["skipped_at"]),
                "opportunity_key": str(r["opportunity_key"]),
                "match": str(r["match_name"]),
                "sport": str(r["sport"]),
                "market": str(r["market"]),
                "roi_pct": float(r["roi_pct"]) if r["roi_pct"] is not None else None,
                "mode": str(r["mode"]),
                "reason_code": str(r["reason_code"]),
                "reason_label_sk": str(r["reason_label_sk"]),
                "detail": str(r["detail"]),
            }
            for r in rows
        ]

    def record_skip(
        self,
        *,
        opportunity_key: str,
        match_name: str,
        sport: str = "",
        market: str = "",
        roi_pct: float | None = None,
        mode: str = "DRY_RUN",
        reason_code: str = "other",
        reason_label_sk: str = "",
        detail: str = "",
        skipped_at: float | None = None,
        max_rows: int = 50,
        episode_tag: str | None = None,
        episode_since: float | None = None,
        dedup_sec: float = 0.0,
    ) -> dict[str, Any]:
        """Keep durable per-episode reasons and the bounded recent UI window in one transaction."""
        with self._lock:
            now = self._now(skipped_at)
            clean_key = sanitize_pilot_text(str(opportunity_key or ""))
            if len(clean_key) > 160:
                clean_key = hashlib.sha256(str(opportunity_key).encode()).hexdigest()
            clean_match = sanitize_pilot_text(str(match_name or ""))[:160]
            clean_sport = sanitize_pilot_text(str(sport or ""))[:64]
            clean_market = sanitize_pilot_text(str(market or ""))[:96]
            clean_mode = str(mode).upper()
            if clean_mode == "AUTO":
                clean_mode = self.effective_mode(self.get_config(),
                    master_env_live_allowed=is_pilot_env_live_allowed(self._env)).value.upper()
            if clean_mode not in ("LIVE", "DRY_RUN", "OFF", "HALTED", "UNKNOWN"):
                clean_mode = "UNKNOWN"
            clean_code = sanitize_pilot_text(str(reason_code or "other")).strip().lower()[:64] or "other"
            clean_label = sanitize_pilot_text(str(reason_label_sk or clean_code))[:160]
            clean_detail = sanitize_pilot_text(str(detail or ""))[:240]
            roi_val: float | None = None
            if isinstance(roi_pct, (int, float)) and not isinstance(roi_pct, bool) and math.isfinite(float(roi_pct)):
                roi_val = round(float(roi_pct), 2)
            keep = max(1, min(int(max_rows), 50))
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if episode_tag:
                    receipt = self._conn.execute(
                        "INSERT INTO pilot_skip_receipts VALUES (?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(episode_tag,mode,reason_code) DO UPDATE SET "
                        "last_at=excluded.last_at, detail=excluded.detail "
                        "WHERE excluded.last_at >= pilot_skip_receipts.last_at + ?",
                        (episode_tag, clean_key, episode_since, clean_mode, clean_code,
                         now, now, clean_detail, dedup_sec))
                    if not receipt.rowcount:
                        self._conn.execute("COMMIT")
                        return {"deduplicated": True, "reason_code": clean_code}
                self._conn.execute(
                    "INSERT INTO pilot_skips("
                    "skipped_at, opportunity_key, match_name, sport, market, roi_pct, mode, "
                    "reason_code, reason_label_sk, detail"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        now,
                        clean_key,
                        clean_match,
                        clean_sport,
                        clean_market,
                        roi_val,
                        clean_mode,
                        clean_code,
                        clean_label,
                        clean_detail,
                    ),
                )
                self._conn.execute(
                    "DELETE FROM pilot_skips WHERE seq NOT IN ("
                    "SELECT seq FROM pilot_skips ORDER BY skipped_at DESC, seq DESC LIMIT ?"
                    ")",
                    (keep,),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            return {
                "skipped_at": now,
                "opportunity_key": clean_key,
                "match": clean_match,
                "sport": clean_sport,
                "market": clean_market,
                "roi_pct": roi_val,
                "mode": clean_mode,
                "reason_code": clean_code,
                "reason_label_sk": clean_label,
                "detail": clean_detail,
            }

    def get_recent_skips(self, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            return self._read_recent_skips_tx(limit=limit)

    def list_attempts(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pilot_attempts ORDER BY started_at DESC, attempt_id DESC LIMIT ? OFFSET ?",
                (int(limit), int(offset)),
            ).fetchall()
            return [dict(r) for r in rows]

    def attempts_overview(
        self, *, limit: int = 50, offset: int = 0, category: str | None = None, bookmaker: str | None = None,
        since: float | None = None,
    ) -> dict[str, Any]:
        """Classified attempts, newest first. The summary covers every row matching ``bookmaker`` and ``since``."""
        where = "started_at >= ? AND (? IS NULL OR ? IN (leg1_bookmaker, leg2_bookmaker))"
        with self._lock:
            # The category needs only status and reason. Waterfalls are read for the visible page alone.
            rows = self._conn.execute(
                "SELECT attempt_id, mode, status, started_at, finished_at, match_name, sport, market, leg1_bookmaker, "
                f"leg2_bookmaker, leg1_ticket_id, leg2_ticket_id, reason FROM pilot_attempts WHERE {where} "
                "ORDER BY started_at DESC, attempt_id DESC",
                (0.0 if since is None else float(since), bookmaker, bookmaker),
            ).fetchall()
        outcomes = [classify_attempt(dict(r)) for r in rows]
        hits = [r for r, o in zip(rows, outcomes) if category in (None, o["category"])]
        page = hits[offset:offset + limit]
        with self._lock:
            metas = dict(self._conn.execute(
                f"SELECT attempt_id, meta_json FROM pilot_attempts WHERE attempt_id IN ({','.join('?' * len(page))})",
                [r["attempt_id"] for r in page],
            ).fetchall()) if page else {}
        items = []
        for r in page:
            waterfall = json.loads(metas.get(r["attempt_id"], "{}")).get("latency_waterfall")
            items.append({
                "attempt_id": r["attempt_id"], "mode": r["mode"], "status": r["status"],
                "dry_run": r["mode"] == "DRY_RUN", "started_at": r["started_at"], "finished_at": r["finished_at"],
                "match": r["match_name"], "sport": r["sport"], "market": r["market"],
                "leg1": {"bookmaker": r["leg1_bookmaker"], "ticket_id": r["leg1_ticket_id"]},
                "leg2": {"bookmaker": r["leg2_bookmaker"], "ticket_id": r["leg2_ticket_id"]},
                # Rows written before R34c carry the balance in this one reason.
                "reason": "insufficient_balance" if r["reason"].startswith("insufficient_balance:") else r["reason"],
                "latency_waterfall": waterfall, "outcome": classify_attempt(dict(r), waterfall),
            })
        return {"total": len(hits), "summary": summarize_outcomes(outcomes), "items": items}

__all__ = [
    "PilotConfigState",
    "PilotStore",
]
