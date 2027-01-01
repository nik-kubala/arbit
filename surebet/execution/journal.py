"""Crash-safe SQLite WAL transition journal with SHA-256 command idempotency.

Provides pre-submit durable intent recording, monotonic ``seq`` append-only
history, canonical payload SHA-256 idempotency, strict integrity verification,
and crash recovery. Pure Python stdlib only, 100% offline.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any


class ExecutionError(Exception):
    """Base error for execution state machine and journal operations."""


class LiveExecutionForbiddenError(ExecutionError):
    """Raised if live bookmaker submission is ever requested in Phase B offline mode."""


class IdempotencyConflictError(ExecutionError):
    """Raised when a ``command_id`` is reused with a different canonical payload."""


class JournalIntegrityError(ExecutionError):
    """Raised when persisted SQLite journal state fails structural/chain invariants."""


class ExecutionNotFoundError(ExecutionError):
    """Raised when an execution_id does not exist in the journal."""


class InvalidStateTransitionError(ExecutionError):
    """Raised when an illegal state transition is attempted."""


class UncertainOutcomeRetryForbiddenError(ExecutionError):
    """Raised when any retry/resubmit is attempted from a ``*_UNCERTAIN`` state."""


class BalanceDeltaInsufficientError(ExecutionError):
    """Raised when balance delta alone is supplied instead of CancellationProof + LedgerRefundConfirmation."""


class StornoConfirmationError(ExecutionError):
    """Raised when storno confirmation proofs are missing, invalid, or mismatched."""


class ExecutionState(str, Enum):
    """Explicit deterministic states for the 2-leg execution state machine."""

    PLANNED = "PLANNED"
    LEG1_SUBMITTING = "LEG1_SUBMITTING"
    LEG1_CONFIRMED = "LEG1_CONFIRMED"
    LEG1_CAPPED = "LEG1_CAPPED"
    LEG1_REJECTED = "LEG1_REJECTED"
    LEG1_UNCERTAIN = "LEG1_UNCERTAIN"
    LEG2_RECALC = "LEG2_RECALC"
    LEG2_SUBMITTING = "LEG2_SUBMITTING"
    LEG2_UNCERTAIN = "LEG2_UNCERTAIN"
    LEG2_REJECTED_STORNO_NEEDED = "LEG2_REJECTED_STORNO_NEEDED"
    HEDGED = "HEDGED"
    STORNO_SUBMITTING = "STORNO_SUBMITTING"
    STORNO_CONFIRMED = "STORNO_CONFIRMED"
    STORNO_UNCERTAIN = "STORNO_UNCERTAIN"
    ABORTED = "ABORTED"
    MANUAL_INTERVENTION_REQUIRED = "MANUAL_INTERVENTION_REQUIRED"


TERMINAL_STATES: frozenset[ExecutionState] = frozenset(
    {
        ExecutionState.HEDGED,
        ExecutionState.STORNO_CONFIRMED,
        ExecutionState.ABORTED,
        ExecutionState.MANUAL_INTERVENTION_REQUIRED,
    }
)

UNCERTAIN_STATES: frozenset[ExecutionState] = frozenset(
    {
        ExecutionState.LEG1_UNCERTAIN,
        ExecutionState.LEG2_UNCERTAIN,
        ExecutionState.STORNO_UNCERTAIN,
    }
)

SUBMITTING_TO_UNCERTAIN: dict[ExecutionState, tuple[ExecutionState, str]] = {
    ExecutionState.LEG1_SUBMITTING: (ExecutionState.LEG1_UNCERTAIN, "LEG1"),
    ExecutionState.LEG2_SUBMITTING: (ExecutionState.LEG2_UNCERTAIN, "LEG2"),
    ExecutionState.STORNO_SUBMITTING: (ExecutionState.STORNO_UNCERTAIN, "STORNO"),
}

ALLOWED_TRANSITIONS: dict[ExecutionState, frozenset[ExecutionState]] = {
    ExecutionState.PLANNED: frozenset({ExecutionState.LEG1_SUBMITTING, ExecutionState.ABORTED}),
    ExecutionState.LEG1_SUBMITTING: frozenset(
        {
            ExecutionState.LEG1_CONFIRMED,
            ExecutionState.LEG1_CAPPED,
            ExecutionState.LEG1_REJECTED,
            ExecutionState.LEG1_UNCERTAIN,
        }
    ),
    ExecutionState.LEG1_CONFIRMED: frozenset(
        {
            ExecutionState.LEG2_RECALC,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG1_CAPPED: frozenset(
        {
            ExecutionState.LEG2_RECALC,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG1_REJECTED: frozenset({ExecutionState.ABORTED, ExecutionState.MANUAL_INTERVENTION_REQUIRED}),
    ExecutionState.LEG1_UNCERTAIN: frozenset(
        {
            ExecutionState.LEG1_CONFIRMED,
            ExecutionState.LEG1_CAPPED,
            ExecutionState.LEG1_REJECTED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG2_RECALC: frozenset(
        {
            ExecutionState.LEG2_SUBMITTING,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG2_SUBMITTING: frozenset(
        {
            ExecutionState.HEDGED,
            ExecutionState.LEG2_UNCERTAIN,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG2_UNCERTAIN: frozenset(
        {
            ExecutionState.HEDGED,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG2_REJECTED_STORNO_NEEDED: frozenset(
        {ExecutionState.STORNO_SUBMITTING, ExecutionState.MANUAL_INTERVENTION_REQUIRED}
    ),
    ExecutionState.STORNO_SUBMITTING: frozenset(
        {
            ExecutionState.STORNO_CONFIRMED,
            ExecutionState.STORNO_UNCERTAIN,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.STORNO_UNCERTAIN: frozenset(
        {ExecutionState.STORNO_CONFIRMED, ExecutionState.MANUAL_INTERVENTION_REQUIRED}
    ),
    ExecutionState.HEDGED: frozenset(),
    ExecutionState.STORNO_CONFIRMED: frozenset(),
    ExecutionState.ABORTED: frozenset(),
    ExecutionState.MANUAL_INTERVENTION_REQUIRED: frozenset(),
}

ALLOWED_CANCELLATION_EVIDENCE_TYPES: frozenset[str] = frozenset(
    {
        "provider_cancellation_receipt",
        "provider_ticket_cancelled",
        "provider_storno_receipt",
        "provider_api_cancellation",
        "operator_verified_cancellation_receipt",
    }
)

ALLOWED_LEDGER_REFUND_SOURCES: frozenset[str] = frozenset(
    {
        "ledger_payment",
        "ledger_credit",
        "ledger_refund",
        "account_statement_credit",
        "bank_or_wallet_ledger_entry",
    }
)

ALLOWED_PROVIDER_OUTCOME_EVIDENCE_TYPES: frozenset[str] = frozenset(
    {
        "provider_ticket_query",
        "provider_order_status",
        "provider_receipt",
        "provider_rejection_receipt",
        "account_history_ticket",
    }
)


def _normalize_for_json(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float not allowed in canonical JSON: {value!r}")
        return 0.0 if value == 0.0 else value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"Non-finite Decimal not allowed in canonical JSON: {value!r}")
        return "0" if value == 0 else format(value, "f")
    if isinstance(value, Fraction):
        return {"__fraction__": [value.numerator, value.denominator]}
    if isinstance(value, Enum):
        return _normalize_for_json(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return _normalize_for_json(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): _normalize_for_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_json(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_normalize_for_json(item) for item in value]
        return sorted(items, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    raise TypeError(f"Unsupported type for canonical JSON: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Serialize value deterministically with sorted keys and compact separators."""
    normalized = _normalize_for_json(value)
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


_REFUND_SLOTS = {
    "RECORD_LEDGER_REFUND": "refund",
    "STORNO_CONFIRM": "ledger_refund",
    "RECONCILE_STORNO": "ledger_refund",
}


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate keys at every depth, including proof and alias fields."""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("schema_invalid")
    return data


class UniqueKeyJSON:
    """Single-argument decoder for broker traffic and stored command evidence."""

    dump = staticmethod(json.dump)
    dumps = staticmethod(json.dumps)

    @staticmethod
    def loads(data: str) -> Any:
        return json.loads(data, object_pairs_hook=unique_json_object)


def _stored_payload(raw: Any) -> dict[str, Any]:
    """Recovery and command replay must see the same unambiguous object."""
    try:
        if isinstance(raw, str):
            payload = UniqueKeyJSON.loads(raw)
            if isinstance(payload, dict):
                return payload
    except (ValueError, RecursionError):
        pass
    raise JournalIntegrityError("Invalid stored command payload")


def _command_payload(command_kind: str, payload: Any, stored: Mapping[str, Any] | None = None) -> Any:
    """Encode normalized refund DTOs without changing explicit JSON or provider evidence."""
    if command_kind in ("RECONCILE_LEG1", "RECONCILE_LEG2") and isinstance(payload, Mapping):
        proof = payload.get("proof")
        if is_dataclass(proof):
            from .state_machine import Leg1ReceiptProof, SubmissionProof
            if type(proof) in (Leg1ReceiptProof, SubmissionProof):
                if proof.schema is not None:
                    from .adapters.provider_receipts import proof_wire
                    return {**payload, "proof": proof_wire(proof)}
                # Preserve the exact historic digest, never drop supplied terms.
                data = asdict(proof)
                extra = (("accepted_cents", "accepted_odds") if type(proof) is Leg1ReceiptProof
                         else ("storno_activated", "ticket_storno_deadline_at"))
                for key in ("schema", "status", "leg", "provider_at", *extra):
                    if data[key] is None:
                        del data[key]
                return {**payload, "proof": data}
    slot = _REFUND_SLOTS.get(command_kind)
    if slot is None or not isinstance(payload, Mapping):
        return payload
    refund = payload.get(slot)
    if not is_dataclass(refund):
        return payload

    # Local import: state_machine imports the journal and owns the proof type.
    from .state_machine import LedgerRefundConfirmation

    if type(refund) is not LedgerRefundConfirmation:
        return payload
    if any(v is not None for v in (refund.schema, refund.credit_finality, refund.provider_status, refund.observed_at)):
        return payload

    fields = asdict(refund)
    for key in ("schema", "credit_finality", "provider_status", "observed_at"):
        del fields[key]
    if refund.direction is not None or refund.entry_type is not None:
        return {**payload, slot: fields}
    if stored is not None:
        # A short-lived writer persisted both nulls. Select its encoding from
        # the stored shape only; every value in the digest comes from the caller.
        proof = stored["payload"].get(slot)
        if (
            isinstance(proof, dict) and proof.keys() == fields.keys()
            and proof["direction"] is None and proof["entry_type"] is None
        ):
            return {**payload, slot: fields}

    del fields["direction"], fields["entry_type"]
    return {**payload, slot: fields}


def payload_sha256(command_kind: str, execution_id: str, payload: Any) -> str:
    """Compute canonical SHA-256 digest binding command_kind, execution_id, and payload."""
    body = canonical_json(
        {
            "command_kind": command_kind,
            "execution_id": execution_id,
            "payload": _command_payload(command_kind, payload),
        }
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IntentSpec:
    """Pre-submit durable intent specification recorded BEFORE any external call."""

    intent_id: str
    phase: str  # "LEG1" | "LEG2" | "STORNO"
    bookmaker: str
    stake_cents: int
    price: str | None = None


@dataclass(frozen=True)
class IntentRecord:
    """Persisted pre-submit intent row."""

    intent_id: str
    execution_id: str
    phase: str
    command_id: str
    payload_sha256: str
    bookmaker: str
    stake_cents: int
    price: str | None
    status: str
    created_seq: int
    resolved_seq: int | None


@dataclass(frozen=True)
class JournalEntry:
    """Immutable append-only transition entry from SQLite WAL journal."""

    seq: int
    execution_id: str
    command_id: str
    command_kind: str
    payload_sha256: str
    from_state: ExecutionState | None
    to_state: ExecutionState
    event_type: str
    payload: dict[str, Any]
    result: dict[str, Any]
    recorded_at: float


@dataclass(frozen=True)
class ExecutionRecord:
    """Persisted execution snapshot and mutable runtime state."""

    execution_id: str
    state: ExecutionState
    version: int
    created_at: float
    updated_at: float
    snapshot: dict[str, Any]
    runtime: dict[str, Any]


@dataclass(frozen=True)
class JournalCommitResult:
    """Result returned by durable journal commands (fresh or idempotent replay)."""

    seq: int
    state: ExecutionState
    result: dict[str, Any]
    replayed: bool


@dataclass(frozen=True)
class RecoveredExecution:
    """Reconstructed execution state and audit trail after restart/recovery."""

    execution_id: str
    state: ExecutionState
    previous_state: ExecutionState
    recovered_from_inflight: bool
    record: ExecutionRecord
    entries: tuple[JournalEntry, ...]
    intents: tuple[IntentRecord, ...]


_ALL_STATES_SQL = ",".join(repr(s.value) for s in ExecutionState)

_DDL: tuple[str, ...] = (
    # Admission witnesses have their own sequence. A witness is neither a PLAN
    # nor permission to dispatch. A crash before reservation can leave one orphan.
    """CREATE TABLE IF NOT EXISTS admission_witnesses (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        execution_id TEXT NOT NULL,
        witness_id TEXT NOT NULL UNIQUE,
        binding TEXT NOT NULL CHECK(length(binding)=64),
        first_book TEXT NOT NULL, second_book TEXT NOT NULL,
        ledger_seq INTEGER NOT NULL CHECK(ledger_seq>0),
        ledger_event TEXT NOT NULL
    ) STRICT""",
    """CREATE TRIGGER IF NOT EXISTS admission_witnesses_no_update BEFORE UPDATE ON admission_witnesses
        BEGIN SELECT RAISE(ABORT, 'admission witnesses are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS admission_witnesses_no_delete BEFORE DELETE ON admission_witnesses
        BEGIN SELECT RAISE(ABORT, 'admission witnesses are append-only'); END""",
    f"""CREATE TABLE IF NOT EXISTS executions (
        execution_id TEXT PRIMARY KEY CHECK (length(execution_id) > 0),
        state TEXT NOT NULL CHECK (state IN ({_ALL_STATES_SQL})),
        version INTEGER NOT NULL CHECK (version >= 0),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json)),
        runtime_json TEXT NOT NULL CHECK (json_valid(runtime_json))
    ) STRICT""",
    f"""CREATE TABLE IF NOT EXISTS journal_entries (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        execution_id TEXT NOT NULL REFERENCES executions(execution_id) ON DELETE RESTRICT,
        command_id TEXT NOT NULL UNIQUE CHECK (length(command_id) > 0),
        command_kind TEXT NOT NULL CHECK (length(command_kind) > 0),
        payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
        from_state TEXT CHECK (from_state IS NULL OR from_state IN ({_ALL_STATES_SQL})),
        to_state TEXT NOT NULL CHECK (to_state IN ({_ALL_STATES_SQL})),
        event_type TEXT NOT NULL CHECK (length(event_type) > 0),
        payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
        result_json TEXT NOT NULL CHECK (json_valid(result_json)),
        recorded_at REAL NOT NULL
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS intents (
        intent_id TEXT PRIMARY KEY CHECK (length(intent_id) > 0),
        execution_id TEXT NOT NULL REFERENCES executions(execution_id) ON DELETE RESTRICT,
        phase TEXT NOT NULL CHECK (phase IN ('LEG1', 'LEG2', 'STORNO')),
        command_id TEXT NOT NULL UNIQUE CHECK (length(command_id) > 0),
        payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
        bookmaker TEXT NOT NULL CHECK (length(bookmaker) > 0),
        stake_cents INTEGER NOT NULL CHECK (stake_cents >= 0),
        price TEXT,
        status TEXT NOT NULL CHECK (status IN ('PENDING', 'CONFIRMED', 'CAPPED', 'REJECTED', 'UNCERTAIN', 'RECONCILED', 'MANUAL')),
        created_seq INTEGER NOT NULL REFERENCES journal_entries(seq) ON DELETE RESTRICT,
        resolved_seq INTEGER REFERENCES journal_entries(seq) ON DELETE RESTRICT,
        UNIQUE (execution_id, phase)
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS idx_journal_exec_seq ON journal_entries(execution_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_intents_exec_phase ON intents(execution_id, phase)",
    "CREATE INDEX IF NOT EXISTS idx_executions_state ON executions(state)",
    """CREATE TRIGGER IF NOT EXISTS journal_entries_no_update
       BEFORE UPDATE ON journal_entries
       BEGIN SELECT RAISE(ABORT, 'journal_entries is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS journal_entries_no_delete
       BEFORE DELETE ON journal_entries
       BEGIN SELECT RAISE(ABORT, 'journal_entries is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS intents_no_delete
       BEFORE DELETE ON intents
       BEGIN SELECT RAISE(ABORT, 'intents cannot be deleted'); END""",
    """CREATE TRIGGER IF NOT EXISTS executions_no_delete
       BEFORE DELETE ON executions
       BEGIN SELECT RAISE(ABORT, 'executions cannot be deleted'); END""",
)


class ExecutionJournal:
    """Crash-safe SQLite WAL transition journal with command idempotency."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._is_memory = self.db_path == ":memory:" or self.db_path.startswith("file::memory:")
        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 15000")
        if not self._is_memory:
            mode = self._conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise JournalIntegrityError(f"Expected SQLite WAL mode, got {mode!r}")
            self._conn.execute("PRAGMA synchronous = FULL")
            sync_val = int(self._conn.execute("PRAGMA synchronous").fetchone()[0])
            if sync_val < 2:
                raise JournalIntegrityError(f"Expected SQLite synchronous >= FULL (2), got {sync_val!r}")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in _DDL:
                self._conn.execute(stmt)
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    @property
    def journal_mode(self) -> str:
        return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    def close(self) -> None:
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> ExecutionJournal:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def checkpoint(self) -> tuple[int, int, int]:
        """Run WAL checkpoint(TRUNCATE) when backed by a file."""
        if self._is_memory:
            return (0, 0, 0)
        row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return (int(row[0]), int(row[1]), int(row[2]))

    @staticmethod
    def _validate_command_id(command_id: str) -> None:
        if not isinstance(command_id, str) or not command_id.strip():
            raise ValueError("command_id must be a non-empty string")

    @staticmethod
    def _validate_recorded_at(recorded_at: float) -> float:
        if isinstance(recorded_at, bool) or not isinstance(recorded_at, (int, float)):
            raise ValueError(f"Invalid recorded_at timestamp: {recorded_at!r}")
        try:
            f = float(recorded_at)
        except OverflowError as exc:
            raise ValueError(f"Invalid recorded_at timestamp: {recorded_at!r}") from exc
        if not math.isfinite(f):
            raise ValueError(f"Invalid recorded_at timestamp: {recorded_at!r}")
        return 0.0 if f == 0.0 else f

    def _command_row(self, command_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT seq, execution_id, command_kind, payload_sha256, payload_json, to_state, result_json "
            "FROM journal_entries WHERE command_id = ?",
            (command_id,),
        ).fetchone()
        if row is None:
            return None

        # Verify the stored command independently of the caller, before using
        # its shape for replay. Use the same canonical digest as recovery.
        try:
            stored = dict(row)
            payload = _stored_payload(stored.pop("payload_json"))
            digest = payload_sha256(stored["command_kind"], stored["execution_id"], payload)
            if stored["payload_sha256"] != digest:
                raise JournalIntegrityError("Stored command payload digest mismatch")
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            raise JournalIntegrityError("Invalid stored command payload") from None
        stored["payload"] = payload
        return stored

    @staticmethod
    def _lookup_idempotency(
        row: Mapping[str, Any] | None,
        command_id: str,
        command_kind: str,
        execution_id: str,
        digest: str,
        *,
        expected_kinds: set[str] | frozenset[str] | None = None,
        raw_payload: Any = None,
    ) -> JournalCommitResult | None:
        if row is None:
            return None
        row_kind = row["command_kind"]
        if expected_kinds is not None:
            if row_kind not in expected_kinds or row["execution_id"] != execution_id:
                raise IdempotencyConflictError(
                    f"command_id {command_id!r} already committed for {row['execution_id']!r}/{row_kind!r}"
                )
            expected_digest = digest if row_kind == command_kind else payload_sha256(
                row_kind, execution_id, _command_payload(row_kind, raw_payload, row)
            )
            if row["payload_sha256"] != expected_digest:
                raise IdempotencyConflictError(
                    f"command_id {command_id!r} already committed with a different payload/command"
                )
        elif (
            row_kind != command_kind
            or row["execution_id"] != execution_id
            or row["payload_sha256"] != digest
        ):
            raise IdempotencyConflictError(
                f"command_id {command_id!r} already committed with a different payload/command"
            )
        return JournalCommitResult(
            seq=int(row["seq"]),
            state=ExecutionState(row["to_state"]),
            result=json.loads(row["result_json"]),
            replayed=True,
        )

    def create_execution(
        self,
        command_id: str,
        execution_id: str,
        *,
        initial_state: ExecutionState = ExecutionState.PLANNED,
        snapshot: Mapping[str, Any],
        runtime: Mapping[str, Any],
        payload: Mapping[str, Any],
        recorded_at: float,
        crash_hook: Callable[[str], None] | None = None,
    ) -> JournalCommitResult:
        """Create a new execution record and initial journal entry atomically."""
        self._validate_command_id(command_id)
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise ValueError("execution_id must be a non-empty string")
        ts = self._validate_recorded_at(recorded_at)
        command_kind = "PLAN"
        digest = payload_sha256(command_kind, execution_id, payload)
        snap_str = canonical_json(snapshot)
        run_str = canonical_json(runtime)
        payload_str = canonical_json(payload)
        res_obj = {"execution_id": execution_id, "state": initial_state.value, "version": 1}
        res_str = canonical_json(res_obj)

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            replay = self._lookup_idempotency(
                self._command_row(command_id), command_id, command_kind, execution_id, digest
            )
            if replay is not None:
                self._conn.execute("ROLLBACK")
                return replay

            existing = self._conn.execute(
                "SELECT 1 FROM executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()
            if existing is not None:
                raise JournalIntegrityError(f"Execution {execution_id!r} already exists")

            self._conn.execute(
                "INSERT INTO executions(execution_id, state, version, created_at, updated_at, snapshot_json, runtime_json) "
                "VALUES(?, ?, 1, ?, ?, ?, ?)",
                (execution_id, initial_state.value, ts, ts, snap_str, run_str),
            )
            cur = self._conn.execute(
                "INSERT INTO journal_entries(execution_id, command_id, command_kind, payload_sha256, "
                "from_state, to_state, event_type, payload_json, result_json, recorded_at) "
                "VALUES(?, ?, ?, ?, NULL, ?, 'EXECUTION_PLANNED', ?, ?, ?)",
                (execution_id, command_id, command_kind, digest, initial_state.value, payload_str, res_str, ts),
            )
            seq = int(cur.lastrowid)
            if crash_hook is not None:
                crash_hook("before_commit")
            self._conn.execute("COMMIT")
            if crash_hook is not None:
                crash_hook("after_commit")
            return JournalCommitResult(seq=seq, state=initial_state, result=res_obj, replayed=False)
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def check_idempotency(
        self,
        command_id: str,
        command_kind: str,
        execution_id: str,
        payload: Any,
    ) -> JournalCommitResult | None:
        """Read-only check for command_id replay or payload conflict."""
        self._validate_command_id(command_id)
        row = self._command_row(command_id)
        digest = payload_sha256(command_kind, execution_id, _command_payload(command_kind, payload, row))
        return self._lookup_idempotency(row, command_id, command_kind, execution_id, digest)

    def replay_if_committed(
        self,
        command_id: str,
        expected_kinds: set[str] | frozenset[str],
        execution_id: str,
        payload: Any,
    ) -> JournalCommitResult | None:
        """Check whether ``command_id`` already committed under one of ``expected_kinds``.

        Raises ``IdempotencyConflictError`` if ``command_id`` exists with a different
        kind, execution_id, or canonical payload digest.
        """
        self._validate_command_id(command_id)
        row = self._command_row(command_id)
        if row is None:
            return None
        kind = row["command_kind"]
        if kind not in expected_kinds or row["execution_id"] != execution_id:
            raise IdempotencyConflictError(
                f"command_id {command_id!r} already committed for {row['execution_id']!r}/{kind!r}"
            )
        digest = payload_sha256(kind, execution_id, _command_payload(kind, payload, row))
        if row["payload_sha256"] != digest:
            raise IdempotencyConflictError(
                f"command_id {command_id!r} already committed with a different payload"
            )
        return JournalCommitResult(
            seq=int(row["seq"]),
            state=ExecutionState(row["to_state"]),
            result=json.loads(row["result_json"]),
            replayed=True,
        )

    def record_transition(
        self,
        command_id: str,
        execution_id: str,
        *,
        command_kind: str,
        expected_kinds: set[str] | frozenset[str] | None = None,
        allowed_from: set[ExecutionState] | frozenset[ExecutionState],
        to_state: ExecutionState,
        event_type: str,
        payload: Mapping[str, Any],
        runtime_updater: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        intent_spec: IntentSpec | None = None,
        intent_status_update: tuple[str, str] | None = None,
        result_builder: Callable[[ExecutionState, dict[str, Any]], dict[str, Any]] | None = None,
        recorded_at: float,
        crash_hook: Callable[[str], None] | None = None,
    ) -> JournalCommitResult:
        """Atomically validate state, persist optional pre-submit intent, update state, and append journal entry."""
        self._validate_command_id(command_id)
        ts = self._validate_recorded_at(recorded_at)
        # Serialize before taking the write lock. Only a projected refund needs
        # the transactional lookup to decide which encoding to hash.
        encoded = _command_payload(command_kind, payload)
        digest = payload_sha256(command_kind, execution_id, payload) if encoded is payload else None
        payload_str = canonical_json(encoded)

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._command_row(command_id)
            if digest is None:
                if row is not None:
                    encoded = _command_payload(command_kind, payload, row)
                digest = payload_sha256(command_kind, execution_id, encoded)
            replay = self._lookup_idempotency(
                row,
                command_id,
                command_kind,
                execution_id,
                digest,
                expected_kinds=expected_kinds,
                raw_payload=payload,
            )
            if replay is not None:
                self._conn.execute("ROLLBACK")
                return replay

            row = self._conn.execute(
                "SELECT execution_id, state, version, runtime_json FROM executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise ExecutionNotFoundError(f"Execution {execution_id!r} not found")

            current_state = ExecutionState(row["state"])
            current_version = int(row["version"])
            if current_state not in allowed_from:
                raise InvalidStateTransitionError(
                    f"Cannot transition {execution_id!r} via {event_type!r} from {current_state.value} to {to_state.value}"
                )

            runtime = json.loads(row["runtime_json"])
            new_runtime = runtime_updater(dict(runtime)) if runtime_updater is not None else runtime
            new_run_str = canonical_json(new_runtime)
            res_obj = (
                result_builder(to_state, new_runtime)
                if result_builder is not None
                else {"execution_id": execution_id, "state": to_state.value}
            )
            res_str = canonical_json(res_obj)

            cur = self._conn.execute(
                "INSERT INTO journal_entries(execution_id, command_id, command_kind, payload_sha256, "
                "from_state, to_state, event_type, payload_json, result_json, recorded_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    execution_id,
                    command_id,
                    command_kind,
                    digest,
                    current_state.value,
                    to_state.value,
                    event_type,
                    payload_str,
                    res_str,
                    ts,
                ),
            )
            seq = int(cur.lastrowid)

            if intent_spec is not None:
                if isinstance(intent_spec.stake_cents, bool) or not isinstance(intent_spec.stake_cents, int) or intent_spec.stake_cents < 0:
                    raise ValueError("intent_spec.stake_cents must be a non-negative integer")
                self._conn.execute(
                    "INSERT INTO intents(intent_id, execution_id, phase, command_id, payload_sha256, "
                    "bookmaker, stake_cents, price, status, created_seq, resolved_seq) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, NULL)",
                    (
                        intent_spec.intent_id,
                        execution_id,
                        intent_spec.phase,
                        command_id,
                        digest,
                        intent_spec.bookmaker,
                        intent_spec.stake_cents,
                        intent_spec.price,
                        seq,
                    ),
                )

            if intent_status_update is not None:
                phase, new_intent_status = intent_status_update
                updated = self._conn.execute(
                    "UPDATE intents SET status = ?, resolved_seq = ? WHERE execution_id = ? AND phase = ?",
                    (new_intent_status, seq, execution_id, phase),
                )
                if updated.rowcount != 1:
                    raise JournalIntegrityError(
                        f"Missing intent row for execution={execution_id!r}, phase={phase!r}"
                    )

            upd = self._conn.execute(
                "UPDATE executions SET state = ?, version = version + 1, updated_at = ?, runtime_json = ? "
                "WHERE execution_id = ? AND version = ?",
                (to_state.value, ts, new_run_str, execution_id, current_version),
            )
            if upd.rowcount != 1:
                raise JournalIntegrityError(f"Concurrent version conflict for {execution_id!r}")

            if crash_hook is not None:
                crash_hook("before_commit")
            self._conn.execute("COMMIT")
            if crash_hook is not None:
                crash_hook("after_commit")
            return JournalCommitResult(seq=seq, state=to_state, result=res_obj, replayed=False)
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _row_to_execution_record(row: sqlite3.Row) -> ExecutionRecord:
        return ExecutionRecord(
            execution_id=row["execution_id"],
            state=ExecutionState(row["state"]),
            version=int(row["version"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            snapshot=_stored_payload(row["snapshot_json"]),
            runtime=json.loads(row["runtime_json"]),
        )

    def max_recorded_at(self, execution_id: str) -> float:
        value = self._conn.execute(
            "SELECT max(recorded_at) FROM journal_entries WHERE execution_id=?", (execution_id,)
        ).fetchone()[0]
        if type(value) not in (int, float) or not 0 < value < float("inf"):
            raise JournalIntegrityError("Missing execution clock")
        return value

    def submit_plan(self, execution_id: str, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        """Only for new exposure. A bad or legacy plan never blocks protective actions."""
        row = self._conn.execute(
            "SELECT command_kind, payload_json, payload_sha256 FROM journal_entries "
            "WHERE execution_id=? ORDER BY seq LIMIT 1", (execution_id,)
        ).fetchone()
        if not row or row["command_kind"] != "PLAN":
            raise JournalIntegrityError("Missing PLAN")
        plan = _stored_payload(row["payload_json"])
        if (payload_sha256("PLAN", execution_id, plan) != row["payload_sha256"]
                or any(canonical_json(plan.get(k)) != canonical_json(snapshot.get(k))
                       for k in ("event", "ordered_legs", "policy", "pilot_min_roi_bp",
                                 "settlement_completed", "settlement_status", "identity_verified", "is_live",
                                 "detected_at", "roi_pct", "invalid_storno_flags",
                                 "planned_leg1_cents", "planned_leg2_cents"))):
            raise JournalIntegrityError("Invalid submit plan")
        return plan

    def get_execution(self, execution_id: str) -> ExecutionRecord:
        """Load persisted execution record."""
        row = self._conn.execute(
            "SELECT execution_id, state, version, created_at, updated_at, snapshot_json, runtime_json "
            "FROM executions WHERE execution_id = ?",
            (execution_id,),
        ).fetchone()
        if row is None:
            raise ExecutionNotFoundError(f"Execution {execution_id!r} not found")
        return self._row_to_execution_record(row)

    def list_executions(
        self,
        *,
        states: set[ExecutionState] | frozenset[ExecutionState] | None = None,
    ) -> tuple[ExecutionRecord, ...]:
        """List persisted execution records, optionally filtered by state set."""
        if states is not None:
            if not states:
                return ()
            vals = tuple(s.value for s in states)
            placeholders = ",".join("?" for _ in vals)
            rows = self._conn.execute(
                "SELECT execution_id, state, version, created_at, updated_at, snapshot_json, runtime_json "
                f"FROM executions WHERE state IN ({placeholders}) ORDER BY created_at ASC, execution_id ASC",
                vals,
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT execution_id, state, version, created_at, updated_at, snapshot_json, runtime_json "
                "FROM executions ORDER BY created_at ASC, execution_id ASC"
            ).fetchall()
        return tuple(self._row_to_execution_record(r) for r in rows)

    def list_entries(self, execution_id: str) -> tuple[JournalEntry, ...]:
        """Return ordered append-only journal entries for ``execution_id``."""
        rows = self._conn.execute(
            "SELECT seq, execution_id, command_id, command_kind, payload_sha256, "
            "from_state, to_state, event_type, payload_json, result_json, recorded_at "
            "FROM journal_entries WHERE execution_id = ? ORDER BY seq ASC",
            (execution_id,),
        ).fetchall()
        return tuple(
            JournalEntry(
                seq=int(r["seq"]),
                execution_id=r["execution_id"],
                command_id=r["command_id"],
                command_kind=r["command_kind"],
                payload_sha256=r["payload_sha256"],
                from_state=ExecutionState(r["from_state"]) if r["from_state"] is not None else None,
                to_state=ExecutionState(r["to_state"]),
                event_type=r["event_type"],
                payload=_stored_payload(r["payload_json"]),
                result=json.loads(r["result_json"]),
                recorded_at=float(r["recorded_at"]),
            )
            for r in rows
        )

    def list_intents(self, execution_id: str) -> tuple[IntentRecord, ...]:
        """Return persisted pre-submit intents for ``execution_id``."""
        rows = self._conn.execute(
            "SELECT intent_id, execution_id, phase, command_id, payload_sha256, "
            "bookmaker, stake_cents, price, status, created_seq, resolved_seq "
            "FROM intents WHERE execution_id = ? ORDER BY created_seq ASC",
            (execution_id,),
        ).fetchall()
        return tuple(
            IntentRecord(
                intent_id=r["intent_id"],
                execution_id=r["execution_id"],
                phase=r["phase"],
                command_id=r["command_id"],
                payload_sha256=r["payload_sha256"],
                bookmaker=r["bookmaker"],
                stake_cents=int(r["stake_cents"]),
                price=r["price"],
                status=r["status"],
                created_seq=int(r["created_seq"]),
                resolved_seq=int(r["resolved_seq"]) if r["resolved_seq"] is not None else None,
            )
            for r in rows
        )

    def verify_execution_integrity(self, execution_id: str) -> None:
        """Verify SQLite quick_check, FK integrity, payload hashes, version/state chain, intents, and dual proofs."""
        qc = self._conn.execute("PRAGMA quick_check").fetchone()[0]
        if qc != "ok":
            raise JournalIntegrityError(f"SQLite quick_check failed: {qc!r}")
        fk_violations = self._conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise JournalIntegrityError(f"SQLite foreign_key_check failed: {len(fk_violations)} violation(s)")

        rec = self.get_execution(execution_id)
        entries = self.list_entries(execution_id)
        if not entries:
            raise JournalIntegrityError(f"Execution {execution_id!r} has no journal entries")
        if rec.version != len(entries):
            raise JournalIntegrityError(
                f"Execution {execution_id!r} version {rec.version} != journal entry count {len(entries)}"
            )
        if entries[0].from_state is not None:
            raise JournalIntegrityError("First journal entry must have from_state=None")
        if entries[0].to_state != ExecutionState.PLANNED:
            raise JournalIntegrityError(f"First journal entry must enter PLANNED, got {entries[0].to_state.value}")

        prev_seq = 0
        prev_state: ExecutionState | None = None
        entry_seqs: set[int] = set()
        for idx, entry in enumerate(entries):
            if entry.seq <= prev_seq:
                raise JournalIntegrityError(f"Non-monotonic journal seq {entry.seq} <= {prev_seq}")
            entry_seqs.add(entry.seq)
            recomputed = payload_sha256(entry.command_kind, entry.execution_id, entry.payload)
            if recomputed != entry.payload_sha256:
                raise JournalIntegrityError(
                    f"Payload SHA-256 mismatch at seq={entry.seq}: stored {entry.payload_sha256} != {recomputed}"
                )
            if idx > 0:
                if entry.from_state != prev_state:
                    raise JournalIntegrityError(
                        f"Broken state chain at seq={entry.seq}: {entry.from_state} != {prev_state}"
                    )
                assert entry.from_state is not None
                if entry.command_kind in ("RECORD_CANCELLATION_PROOF", "RECORD_LEDGER_REFUND"):
                    if entry.from_state != entry.to_state or entry.from_state not in {
                        ExecutionState.STORNO_SUBMITTING,
                        ExecutionState.STORNO_UNCERTAIN,
                    }:
                        raise JournalIntegrityError(
                            f"Illegal proof self-loop at seq={entry.seq}: {entry.from_state.value}->{entry.to_state.value}"
                        )
                elif entry.command_kind == "RECOVERY":
                    expected = SUBMITTING_TO_UNCERTAIN.get(entry.from_state)
                    if expected is None or expected[0] != entry.to_state:
                        raise JournalIntegrityError(
                            f"Illegal recovery edge at seq={entry.seq}: {entry.from_state.value}->{entry.to_state.value}"
                        )
                else:
                    if entry.to_state not in ALLOWED_TRANSITIONS[entry.from_state]:
                        raise JournalIntegrityError(
                            f"Illegal transition at seq={entry.seq}: {entry.from_state.value}->{entry.to_state.value}"
                        )
            prev_seq = entry.seq
            prev_state = entry.to_state

        if prev_state != rec.state:
            raise JournalIntegrityError(
                f"Execution state {rec.state} != last journal entry state {prev_state}"
            )

        intents = self.list_intents(execution_id)
        by_phase = {i.phase: i for i in intents}
        if any("receipt_schema" in (s.get("event") or {}) for s in (entries[0].payload, rec.snapshot)):
            from .state_machine import ExecutionStateMachine
            try:
                self.submit_plan(execution_id, rec.snapshot)
                ExecutionStateMachine(self, execution_id).verify_receipts(entries, by_phase)
            except (ExecutionError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
                raise JournalIntegrityError("Invalid persisted submit evidence") from None
        for intent in intents:
            if intent.created_seq not in entry_seqs:
                raise JournalIntegrityError(
                    f"Intent {intent.intent_id!r} created_seq={intent.created_seq} not in execution journal"
                )
            if intent.resolved_seq is not None:
                if intent.resolved_seq not in entry_seqs or intent.resolved_seq <= intent.created_seq:
                    raise JournalIntegrityError(
                        f"Intent {intent.intent_id!r} invalid resolved_seq={intent.resolved_seq}"
                    )

        if rec.state in SUBMITTING_TO_UNCERTAIN:
            expected_phase = SUBMITTING_TO_UNCERTAIN[rec.state][1]
            active_intent = by_phase.get(expected_phase)
            if active_intent is None or active_intent.status != "PENDING":
                raise JournalIntegrityError(
                    f"State {rec.state.value} requires PENDING {expected_phase} intent"
                )
            for phase, intent in by_phase.items():
                if phase != expected_phase and intent.status == "PENDING":
                    raise JournalIntegrityError(
                        f"Unexpected PENDING {phase} intent while in {rec.state.value}"
                    )
        else:
            for intent in intents:
                if intent.status == "PENDING":
                    raise JournalIntegrityError(
                        f"Intent {intent.intent_id!r} still PENDING in non-submitting state {rec.state.value}"
                    )

        if rec.state in TERMINAL_STATES:
            for intent in intents:
                if intent.status in ("PENDING", "UNCERTAIN"):
                    raise JournalIntegrityError(
                        f"Intent {intent.intent_id!r} still {intent.status} in terminal state {rec.state.value}"
                    )

        if rec.state == ExecutionState.STORNO_CONFIRMED:
            rt = rec.runtime
            cp = rt.get("cancellation_proof")
            lr = rt.get("ledger_refund_confirmation")
            if not isinstance(cp, Mapping) or not isinstance(lr, Mapping):
                raise JournalIntegrityError("STORNO_CONFIRMED missing dual cancellation + ledger refund proofs")
            if cp.get("ticket_id") != rt.get("leg1_ticket_id") or lr.get("ticket_id") != rt.get("leg1_ticket_id"):
                raise JournalIntegrityError("STORNO_CONFIRMED proof ticket_id mismatch")
            if cp.get("bookmaker") != rt.get("leg1_bookmaker") or lr.get("bookmaker") != rt.get("leg1_bookmaker"):
                raise JournalIntegrityError("STORNO_CONFIRMED proof bookmaker mismatch")
            if lr.get("refunded_cents") != rt.get("leg1_accepted_cents"):
                raise JournalIntegrityError("STORNO_CONFIRMED refunded_cents != leg1_accepted_cents")
            if lr.get("currency") != "EUR":
                raise JournalIntegrityError(f"STORNO_CONFIRMED ledger refund currency must be 'EUR', got {lr.get('currency')!r}")
            cp_ev = cp.get("evidence_type")
            if not isinstance(cp_ev, str) or cp_ev.strip().lower() not in ALLOWED_CANCELLATION_EVIDENCE_TYPES:
                raise JournalIntegrityError(f"STORNO_CONFIRMED disallowed cancellation evidence_type: {cp_ev!r}")
            lr_src = lr.get("source")
            if not isinstance(lr_src, str) or lr_src.strip().lower() not in ALLOWED_LEDGER_REFUND_SOURCES:
                raise JournalIntegrityError(f"STORNO_CONFIRMED disallowed ledger refund source: {lr_src!r}")
            c_ref = str(cp.get("cancellation_ref", "")).strip()
            l_id = str(lr.get("ledger_entry_id", "")).strip()
            if not c_ref or not l_id or c_ref.casefold() == l_id.casefold():
                raise JournalIntegrityError("STORNO_CONFIRMED proofs are missing or not independent")


def recover_execution(
    journal: ExecutionJournal,
    execution_id: str,
    *,
    now_ts: float | None = None,
    crash_hook: Callable[[str], None] | None = None,
) -> RecoveredExecution:
    """Reconstruct an execution from the SQLite WAL journal after crash/restart.

    Any in-flight ``*_SUBMITTING`` state is recovered safely to ``*_UNCERTAIN``
    (never auto-retried!) with an appended durable ``RECOVERY`` journal entry.
    Idempotent across repeated calls.
    """
    if now_ts is not None:
        ts_override = journal._validate_recorded_at(now_ts)
    else:
        ts_override = None

    journal.verify_execution_integrity(execution_id)
    rec = journal.get_execution(execution_id)
    previous_state = rec.state
    recovered_from_inflight = False

    if rec.state in SUBMITTING_TO_UNCERTAIN:
        uncertain_state, phase = SUBMITTING_TO_UNCERTAIN[rec.state]
        ts = rec.updated_at if ts_override is None else ts_override
        cmd_id = f"recover:{execution_id}:v{rec.version}:{rec.state.value}"
        payload = {
            "recovered_from": rec.state.value,
            "recovered_to": uncertain_state.value,
            "phase": phase,
            "version": rec.version,
        }

        def _upd_runtime(rt: dict[str, Any]) -> dict[str, Any]:
            rt["recovered_from_crash"] = True
            rt["uncertain_phase"] = phase
            rt["uncertain_reason"] = f"crash_during_{rec.state.value.lower()}"
            return rt

        journal.record_transition(
            cmd_id,
            execution_id,
            command_kind="RECOVERY",
            allowed_from={rec.state},
            to_state=uncertain_state,
            event_type="CRASH_RECOVERY_TO_UNCERTAIN",
            payload=payload,
            runtime_updater=_upd_runtime,
            intent_status_update=(phase, "UNCERTAIN"),
            recorded_at=ts,
            crash_hook=crash_hook,
        )
        recovered_from_inflight = True
        rec = journal.get_execution(execution_id)

    journal.verify_execution_integrity(execution_id)
    return RecoveredExecution(
        execution_id=execution_id,
        state=rec.state,
        previous_state=previous_state,
        recovered_from_inflight=recovered_from_inflight,
        record=rec,
        entries=journal.list_entries(execution_id),
        intents=journal.list_intents(execution_id),
    )


def recover_all_inflight(
    journal: ExecutionJournal,
    *,
    now_ts: float | None = None,
) -> tuple[RecoveredExecution, ...]:
    """Recover every in-flight ``*_SUBMITTING`` execution in ``journal`` to ``*_UNCERTAIN``."""
    inflight = journal.list_executions(states=frozenset(SUBMITTING_TO_UNCERTAIN.keys()))
    return tuple(
        recover_execution(journal, rec.execution_id, now_ts=now_ts)
        for rec in inflight
    )
