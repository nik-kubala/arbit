"""BetTracker verified daily backup automation, restore verifier, and readiness inspector.

Standalone pure-stdlib + SQLite module and CLI:
    python3 -m surebet.inspector.redesign.bettracker_backup <backup|predeploy|verify|verify-latest|status|prune>

Security and compatibility invariants:
- 100% compatible with `bettracker_schema.py` and `lab-neon/main` commit `87b0bac`:
  - Rejects any unverified SQLite sidecar files (`-wal`, `-shm`, `-journal`) adjacent to a
    backup file or inside the isolated restore verification staging directory.
  - Opens staged restore-verification copies strictly with SQLite `file:...?mode=ro&immutable=1`.
  - Produces single self-contained SQLite backup files materialized via the SQLite online
    backup API (`conn.backup(...)`), checkpointed and switched to `journal_mode=DELETE` with
    zero `-wal`/`-shm`/`-journal` sidecars.
  - Writes canonical JSON `<backup>.sha256` manifests compatible with `bettracker_schema.restore()`
    plus structured `<backup>.meta.json` side-manifests after verification passes.
- Supports both BetTracker v2 (`Ledger`, `user_version=2`) and BetTracker v1 (`BetStore`,
  `user_version=1`) personal databases (`application_id=0x42545452`). Rejects demo databases.
- Never lowers backup safety checks, never enables automated betting, and never prunes the
  last verified backup.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import bettracker_journal as _journal
from . import bettracker_schema as _schema
from .bettracker_backup_limits import BackupError, admission, locked_destination
from .bettracker_reports import boundaries
from .bettracker_store import BetError, _json, _uri

APP_ID = _schema.APP_ID              # 0x42545452 "BTTR"
DEMO_APP_ID = _schema.DEMO_APP_ID    # 0x4254444D "BTDM" — never backed up as production

SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
STAGING_PREFIXES = (".bt-retire-", ".bt-backup-")
BACKUP_SUFFIXES = (".sqlite3", ".sqlite")
SQLITE_MAGIC = b"SQLite format 3\x00"
DEFAULT_MAX_AGE_HOURS = 36.0
DEFAULT_RETENTION = 3
DEFAULT_BUSY_TIMEOUT_S = 10.0
DEFAULT_BACKUP_PAGES = 256
META_FORMAT_VERSION = 2

_HASH_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_MANAGED = re.compile(r"bettracker-\d{8}T\d{6}Z-seq\d+-[0-9a-f]{8}\.sqlite3")
_LEGACY_DAILY = re.compile(r"bettracker-(\d{1,17})-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.sqlite")
_DARWIN_SYSTEM_SYMLINKS = (
    {Path("/tmp"): "private/tmp", Path("/var"): "private/var"}
    if sys.platform == "darwin"
    else {}
)

_V1_REQUIRED_TABLES = frozenset({"balances", "bets", "ledger_log", "migrations"})
_V2_REQUIRED_TABLES = frozenset({
    "control", "accounts", "policies", "operations", "plans", "tickets",
    "holds", "attempts", "commands", "events", "entries", "reviews",
    "payments", "legacy_map", "migration_receipt",
})
_V2_REQUIRED_TRIGGERS = frozenset({
    "commands_no_update", "commands_no_delete",
    "events_no_update", "events_no_delete",
    "entries_no_update", "entries_no_delete",
    "policies_no_update", "policies_no_delete",
    "plans_no_update", "plans_no_delete",
    "migration_receipt_no_update", "migration_receipt_no_delete",
})


# ------------------------------------------------------------------ time & fs helpers
def _now_us(now_us: int | None = None) -> int:
    if now_us is None:
        return time.time_ns() // 1000
    if type(now_us) is not int or now_us < 0:
        raise BackupError("invalid_timestamp", 422, "Časová pečiatka musí byť nezáporný integer (µs)")
    return now_us


def _iso_utc(us: int) -> str:
    dt = datetime.fromtimestamp(us / 1_000_000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _compact_utc(us: int) -> str:
    dt = datetime.fromtimestamp(us / 1_000_000, tz=timezone.utc)
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _is_exact_int(value: Any) -> bool:
    return type(value) is int


def _is_allowed_system_symlink(path: Path) -> bool:
    expected = _DARWIN_SYSTEM_SYMLINKS.get(path)
    if expected is None:
        return False
    try:
        return os.readlink(path) == expected
    except OSError:
        return False


def _find_symlink_component(path: Path) -> Path | None:
    cur = Path(path).absolute()
    while True:
        if cur.is_symlink() and not _is_allowed_system_symlink(cur):
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _reject_symlinks(path: Path, label: str = "Cesta") -> Path:
    p = Path(path).absolute()
    bad = _find_symlink_component(p)
    if bad is not None:
        raise BackupError("symlink_rejected", 409, f"{label} obsahuje nepovolený symlink: {bad}")
    return p


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _publish_no_clobber(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except FileExistsError as exc:
        raise BackupError("backup_exists", 409, f"Cieľ zálohy už existuje; nič neprepisujem: {dst.name}") from exc
    except OSError as exc:
        raise BackupError("publish_failed", 500, f"Nepodarilo sa atómovo zverejniť {dst.name}: {exc}") from exc
    _fsync_dir(dst.parent)


def _sidecars_adjacent_to(path: Path) -> list[str]:
    found: list[str] = []
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        side = Path(str(path) + suffix)
        if side.exists() or side.is_symlink():
            found.append(side.name)
    return found


def _sidecars_in_dir(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir() if entry.name.endswith(SQLITE_SIDECAR_SUFFIXES))


def _incomplete_operation(directory: Path) -> bool:
    return any(p.name.startswith(STAGING_PREFIXES) for p in directory.iterdir())


def manifest_path_for(backup_path: str | Path) -> Path:
    """Return canonical `<backup>.sha256` manifest path for a backup DB file."""
    p = Path(backup_path)
    return p.with_name(p.name + ".sha256")


def meta_path_for(backup_path: str | Path) -> Path:
    """Return structured `<backup>.meta.json` side-manifest path for a backup DB file."""
    p = Path(backup_path)
    return p.with_name(p.name + ".meta.json")


def _is_private_dir(st: os.stat_result) -> bool:
    return st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700


def _is_private_file(st: os.stat_result) -> bool:
    return st.st_uid == os.geteuid() and not stat.S_IMODE(st.st_mode) & 0o077


def _ensure_private_backup_dir(backup_dir: Path, *, create: bool = True) -> Path:
    p = _reject_symlinks(backup_dir, "Adresár záloh")
    if not p.exists():
        if not create:
            raise BackupError("missing_dir", 404, f"Adresár záloh neexistuje: {p}")
        # Never chmod an existing directory reached via missing/.. or a racing mkdir.
        missing = []
        parent = p
        while not parent.exists():
            if parent.name == "..":
                raise BackupError("invalid_path", 422, "Nejednoznačná cesta k adresáru záloh.")
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700, exist_ok=True)
            _reject_symlinks(directory, "Adresár záloh")
            _fsync_dir(directory.parent)
    st = p.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise BackupError("not_a_directory", 409, f"Cieľ záloh nie je adresár: {p}")
    if not _is_private_dir(st):
        raise BackupError(
            "insecure_permissions",
            409,
            f"Adresár záloh {p} musí patriť používateľovi a mať práva presne 0700 "
            f"(aktuálne {oct(stat.S_IMODE(st.st_mode))})",
        )
    return p


def _immutable_ro_uri(path: Path) -> str:
    return f"{_uri(Path(path), 'ro')}&immutable=1"


def _connect_immutable(path: Path, *, timeout: float = 2.0) -> sqlite3.Connection:
    conn = sqlite3.connect(_immutable_ro_uri(path), uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


# ------------------------------------------------------------------ verify_backup
def _parse_and_validate_manifest(
    manifest_file: Path,
    *,
    expected_schema_version: int | None,
) -> tuple[dict[str, Any] | None, list[tuple[str, str]]]:
    """Strictly parse and validate `<backup>.sha256` JSON manifest."""
    errs: list[tuple[str, str]] = []
    bad_sym = _find_symlink_component(manifest_file)
    if bad_sym is not None:
        return None, [("manifest_symlink_rejected", f"Manifest zálohy nesmie byť symlink: {bad_sym}")]
    if not manifest_file.exists():
        return None, [("manifest_missing", f"Chýba manifest zálohy: {manifest_file.name}")]
    if not manifest_file.is_file():
        return None, [("manifest_invalid", f"Manifest zálohy nie je regulárny súbor: {manifest_file.name}")]
    try:
        raw_text = manifest_file.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, [("manifest_invalid", f"Manifest zálohy je nečitateľný JSON: {exc}")]
    if not isinstance(data, dict):
        return None, [("manifest_invalid", "Manifest zálohy musí byť JSON objekt")]

    sha = data.get("sha256")
    if not isinstance(sha, str) or not _HASH_RE.match(sha):
        errs.append(("manifest_invalid_sha256", "Manifest neobsahuje platný 64-znakový SHA-256 hex digest"))

    size = data.get("size")
    if not _is_exact_int(size) or size <= 0:
        errs.append(("manifest_invalid_size", "Manifest neobsahuje platnú kladnú veľkosť (size)"))
    elif "size_bytes" in data and (not _is_exact_int(data["size_bytes"]) or data["size_bytes"] != size):
        errs.append(("manifest_invalid_size", "Pole size_bytes v manifeste nesedí so size"))

    app_id = data.get("application_id")
    if app_id == DEMO_APP_ID:
        errs.append(("manifest_invalid_app_id", "Demo databázu BetTrackera nemožno použiť ako overenú zálohu"))
    elif not _is_exact_int(app_id) or app_id != APP_ID:
        errs.append(("manifest_invalid_app_id", "Manifest nemá platné application_id BetTrackera"))

    user_version = data.get("user_version")
    if not _is_exact_int(user_version) or user_version not in (1, 2):
        errs.append(("manifest_invalid_version", "Manifest nemá podporovanú verziu schémy (1 alebo 2)"))
    else:
        if "schema_version" in data and (
            not _is_exact_int(data["schema_version"]) or data["schema_version"] != user_version
        ):
            errs.append(("manifest_invalid_version", "Pole schema_version v manifeste nesedí s user_version"))
        if expected_schema_version is not None and user_version != expected_schema_version:
            errs.append((
                "schema_version_mismatch",
                f"Verzia schémy v manifeste ({user_version}) nesedí s očakávanou ({expected_schema_version})",
            ))

    last_seq = data.get("last_seq")
    if not _is_exact_int(last_seq) or last_seq < 0:
        errs.append(("manifest_invalid_seq", "Manifest neobsahuje platné nezáporné last_seq"))
    elif "seq" in data and (not _is_exact_int(data["seq"]) or data["seq"] != last_seq):
        errs.append(("manifest_invalid_seq", "Pole seq v manifeste nesedí s last_seq"))

    if "created_us" in data and (not _is_exact_int(data["created_us"]) or data["created_us"] < 0):
        errs.append(("manifest_invalid_timestamp", "Pole created_us v manifeste nie je platný nezáporný integer"))

    return (data if not errs else data), errs


def _verify_sqlite_v1(
    conn: sqlite3.Connection,
    expected_seq: int,
) -> tuple[int, int, list[tuple[str, str]]]:
    """Validate BetTracker v1 (BetStore) schema, balances/log parity, and seq continuity."""
    errs: list[tuple[str, str]] = []
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = sorted(_V1_REQUIRED_TABLES - tables)
    if missing:
        errs.append(("schema_missing_tables", f"Chýbajú tabuľky schémy v1: {', '.join(missing)}"))
        return 0, 0, errs

    log_count, min_seq, max_seq = conn.execute(
        "SELECT COUNT(*), COALESCE(MIN(seq), 0), COALESCE(MAX(seq), 0) FROM ledger_log"
    ).fetchone()
    if log_count > 0 and (min_seq != 1 or log_count != max_seq):
        errs.append((
            "journal_continuity_failed",
            f"Nerušená postupnosť ledger_log.seq zlyhala (count={log_count}, min={min_seq}, max={max_seq})",
        ))
    if max_seq != expected_seq:
        errs.append((
            "seq_mismatch",
            f"ledger_log last_seq ({max_seq}) nesedí s manifestom ({expected_seq})",
        ))

    bet_count, bmin, bmax = conn.execute(
        "SELECT COUNT(*), COALESCE(MIN(seq), 0), COALESCE(MAX(seq), 0) FROM bets"
    ).fetchone()
    if bet_count > 0 and (bmin < 1 or bet_count > bmax):
        errs.append((
            "journal_continuity_failed",
            f"Neplatné seq v tabuľke bets (count={bet_count}, min={bmin}, max={bmax})",
        ))

    try:
        rows = _schema._rows_from_sqlite(conn)
        _schema._validate_legacy(rows, demo=False)
    except (BetError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        errs.append(("ledger_continuity_failed", f"Kontrola účtovnej konzistencie v1 zlyhala: {exc}"))

    return int(max_seq), int(log_count), errs


def _verify_sqlite_v2(
    conn: sqlite3.Connection,
    expected_seq: int,
) -> tuple[int, int, dict[str, Any] | None, list[tuple[str, str]]]:
    """Validate BetTracker v2 (Ledger) schema, triggers, receipt, journal invariants, and seq continuity."""
    errs: list[tuple[str, str]] = []
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing_tables = sorted(_V2_REQUIRED_TABLES - tables)
    if missing_tables:
        errs.append(("schema_missing_tables", f"Chýbajú tabuľky schémy v2: {', '.join(missing_tables)}"))
        return 0, 0, None, errs

    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    missing_triggers = sorted(_V2_REQUIRED_TRIGGERS - triggers)
    if missing_triggers:
        errs.append(("schema_missing_triggers", f"Chýbajú insert-only triggery v2: {', '.join(missing_triggers)}"))

    if _schema._read_v2_receipt(conn) is None:
        errs.append(("schema_missing_receipt", "Záloha v2 nemá platný migration_receipt"))

    ctl_rows = conn.execute("SELECT id, stopped, version, restore_pending FROM control").fetchall()
    if len(ctl_rows) != 1 or ctl_rows[0][0] != 1:
        errs.append(("schema_missing_control", "Záloha v2 nemá platný control riadok (id=1)"))
        control_info = None
    else:
        control_info = {
            "stopped": bool(ctl_rows[0][1]),
            "version": int(ctl_rows[0][2]),
            "restore_pending": bool(ctl_rows[0][3]),
        }

    event_count, min_seq, max_seq = conn.execute(
        "SELECT COUNT(*), COALESCE(MIN(seq), 0), COALESCE(MAX(seq), 0) FROM events"
    ).fetchone()
    if event_count > 0 and (min_seq != 1 or event_count != max_seq):
        errs.append((
            "journal_continuity_failed",
            f"Nerušená postupnosť events.seq zlyhala (count={event_count}, min={min_seq}, max={max_seq})",
        ))
    if max_seq != expected_seq:
        errs.append((
            "seq_mismatch",
            f"events last_seq ({max_seq}) nesedí s manifestom ({expected_seq})",
        ))

    if conn.execute("SELECT 1 FROM events WHERE reverses IS NOT NULL AND reverses >= seq LIMIT 1").fetchone():
        errs.append(("journal_continuity_failed", "Denník obsahuje neplatný reverz na rovnaký alebo budúci seq"))

    if conn.execute("SELECT 1 FROM entries WHERE seq > ? LIMIT 1", (max_seq,)).fetchone():
        errs.append(("journal_continuity_failed", "Tabuľka entries obsahuje seq mimo rozsahu events"))

    try:
        _journal.verify(conn)
    except (BetError, sqlite3.Error) as exc:
        errs.append(("ledger_continuity_failed", f"Kontrola účtovných invariantov v2 zlyhala: {exc}"))

    return int(max_seq), int(event_count), control_info, errs


def verify_backup(
    backup_path: str | Path,
    *,
    manifest_path: str | Path | None = None,
    expected_schema_version: int | None = None,
    now_us: int | None = None,
) -> dict[str, Any]:
    """Strictly verify a BetTracker backup via manifest, sidecar rejection, and immutable restore check.

    Never mutates `backup_path` or its parent directory. Copies the single backup file into an
    isolated temporary directory, verifies zero `-wal`/`-shm`/`-journal` sidecars both at the
    source and inside the staging directory, opens strictly with `file:...?mode=ro&immutable=1`,
    runs `PRAGMA integrity_check` + `PRAGMA foreign_key_check` + full page readback, validates
    BetTracker schema (v1 or v2) and ledger/journal seq continuity, and returns a deterministic
    `BackupVerifyResult` dict.
    """
    verified_us = _now_us(now_us)
    bpath = Path(backup_path)
    mpath = Path(manifest_path) if manifest_path is not None else manifest_path_for(bpath)

    checks: dict[str, bool] = {
        "path": False,
        "no_sidecars": False,
        "manifest": False,
        "size": False,
        "sha256": False,
        "restore_stage": False,
        "sqlite_integrity": False,
        "foreign_keys": False,
        "schema": False,
        "ledger_continuity": False,
    }
    error_codes: list[str] = []
    errors: list[str] = []
    sidecars_found: list[str] = []

    def add_error(code: str, msg: str) -> None:
        if code not in error_codes:
            error_codes.append(code)
        errors.append(msg)

    result: dict[str, Any] = {
        "ok": False,
        "backup_path": str(bpath),
        "filename": bpath.name,
        "manifest_path": str(mpath),
        "verified_at": _iso_utc(verified_us),
        "verified_at_us": verified_us,
        "sha256": None,
        "sha256_prefix": None,
        "expected_sha256": None,
        "size_bytes": None,
        "schema_version": None,
        "application_id": None,
        "seq": None,
        "last_seq": None,
        "journal_rows": None,
        "immutable_open": False,
        "sidecars_found": sidecars_found,
        "checks": checks,
        "error_codes": error_codes,
        "errors": errors,
        "control": None,
    }

    # 1. Path & symlink validation (never follow symlinks)
    bad_sym = _find_symlink_component(bpath)
    if bad_sym is not None:
        add_error("symlink_rejected", f"Súbor zálohy nesmie byť symlink ani ležať v symlinku: {bad_sym}")
        return result
    if not bpath.exists():
        add_error("backup_missing", f"Súbor zálohy sa nenašiel: {bpath.name}")
        return result
    if not bpath.is_file():
        add_error("backup_not_regular_file", f"Záloha nie je regulárny súbor: {bpath.name}")
        return result
    st = bpath.lstat()
    if not _is_private_file(st):
        add_error(
            "backup_insecure_permissions",
            f"Súbor zálohy {bpath.name} musí patriť aktuálnemu používateľovi a mať práva 0600 "
            f"bez prístupu pre skupinu a ostatných (aktuálne {oct(stat.S_IMODE(st.st_mode))})",
        )
        return result
    actual_size = st.st_size
    result["size_bytes"] = actual_size
    if actual_size <= 0:
        add_error("backup_empty", f"Súbor zálohy je prázdny: {bpath.name}")
        return result
    checks["path"] = True

    # 2. Reject any SQLite sidecar files (-wal / -shm / -journal) adjacent to backup (87b0bac)
    adjacent_sidecars = _sidecars_adjacent_to(bpath)
    if adjacent_sidecars:
        sidecars_found.extend(adjacent_sidecars)
        add_error(
            "sidecar_present",
            f"Vedľa zálohy {bpath.name} existujú neoverené SQLite sidecar súbory: {', '.join(adjacent_sidecars)}",
        )
        return result
    checks["no_sidecars"] = True

    # 3. Parse and strictly validate `.sha256` manifest
    manifest, manifest_errs = _parse_and_validate_manifest(
        mpath,
        expected_schema_version=expected_schema_version,
    )
    if manifest is not None and isinstance(manifest.get("sha256"), str):
        result["expected_sha256"] = manifest["sha256"]
    if manifest_errs:
        for code, msg in manifest_errs:
            add_error(code, msg)
        return result
    assert manifest is not None
    checks["manifest"] = True

    # 4. Exact byte size & SHA-256 verification
    expected_size: int = manifest["size"]
    expected_sha: str = manifest["sha256"]
    expected_version: int = manifest["user_version"]
    expected_seq: int = manifest["last_seq"]

    if actual_size != expected_size:
        add_error(
            "size_mismatch",
            f"Veľkosť zálohy ({actual_size} B) nesedí s manifestom ({expected_size} B)",
        )
    else:
        checks["size"] = True

    try:
        actual_sha = _file_sha256(bpath)
    except OSError as exc:
        add_error("backup_unreadable", f"Nepodarilo sa prečítať zálohu: {exc}")
        return result

    result["sha256"] = actual_sha
    result["sha256_prefix"] = actual_sha[:12]
    if actual_sha != expected_sha:
        add_error(
            "sha256_mismatch",
            f"SHA-256 zálohy ({actual_sha[:12]}…) nesedí s manifestom ({expected_sha[:12]}…)",
        )
    else:
        checks["sha256"] = True

    if not (checks["size"] and checks["sha256"]):
        return result

    # 5. Isolated temp staging dir + copy + sidecar check + immutable=1 SQLite restore verification
    stage_dir = Path(tempfile.mkdtemp(prefix="bt-verify-")).resolve()
    os.chmod(stage_dir, 0o700)
    conn: sqlite3.Connection | None = None
    mem: sqlite3.Connection | None = None
    try:
        stage_db = stage_dir / "restore_verify.sqlite3"
        shutil.copyfile(bpath, stage_db)
        os.chmod(stage_db, 0o600)

        # Re-check staged copy integrity and zero sidecars in staging dir (guards TOCTOU)
        staged_sidecars = _sidecars_in_dir(stage_dir)
        if staged_sidecars:
            sidecars_found.extend(staged_sidecars)
            checks["no_sidecars"] = False
            add_error(
                "staging_sidecar_present",
                f"V dočasnom staging adresári sa našli zakázané sidecar súbory: {', '.join(staged_sidecars)}",
            )
            return result
        if stage_db.stat().st_size != expected_size or _file_sha256(stage_db) != expected_sha:
            add_error("staging_copy_mismatch", "Dočasná kópia zálohy sa líši od overeného SHA-256")
            return result
        with open(stage_db, "rb") as fh:
            header = fh.read(len(SQLITE_MAGIC))
        if header != SQLITE_MAGIC:
            add_error("invalid_sqlite_header", "Súbor zálohy nemá platnú hlavičku SQLite 3")
            return result
        checks["restore_stage"] = True

        # Strictly open with file:...?mode=ro&immutable=1 (87b0bac)
        try:
            conn = _connect_immutable(stage_db, timeout=2.0)
            integrity_rows = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
            result["immutable_open"] = True
        except sqlite3.Error as exc:
            add_error("sqlite_integrity_failed", f"Otvorenie alebo integrity_check (immutable=1) zlyhalo: {exc}")
            return result

        if integrity_rows != ["ok"]:
            add_error(
                "sqlite_integrity_failed",
                f"PRAGMA integrity_check zlyhal: {'; '.join(str(x) for x in integrity_rows[:5])}",
            )
            return result

        # Full page-by-page restore readback into memory (proves every page is readable)
        try:
            mem = sqlite3.connect(":memory:")
            conn.backup(mem)
            mem.close()
            mem = None
        except sqlite3.Error as exc:
            add_error("sqlite_integrity_failed", f"Testovacia obnova stránok SQLite zlyhala: {exc}")
            return result
        checks["sqlite_integrity"] = True

        try:
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.Error as exc:
            add_error("foreign_key_check_failed", f"PRAGMA foreign_key_check zlyhal: {exc}")
            return result
        if fk_rows:
            add_error("foreign_key_check_failed", f"Záloha porušuje cudzie kľúče ({len(fk_rows)} porušení)")
            return result
        checks["foreign_keys"] = True

        try:
            db_app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
            db_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.Error as exc:
            add_error("schema_unreadable", f"Nepodarilo sa prečítať SQLite hlavičky schémy: {exc}")
            return result

        result["application_id"] = db_app_id
        result["schema_version"] = db_version

        if db_app_id == DEMO_APP_ID:
            add_error("demo_db_rejected", "Demo databázu BetTrackera nemožno overiť ako ostrú zálohu")
            return result
        if db_app_id != APP_ID:
            add_error("app_id_mismatch", f"Neplatné application_id databázy: {hex(db_app_id)}")
            return result
        if db_version != expected_version:
            add_error(
                "schema_version_mismatch",
                f"Verzia schémy v DB ({db_version}) nesedí s manifestom ({expected_version})",
            )
            return result

        try:
            if db_version == 1:
                seq, journal_rows, v_errs = _verify_sqlite_v1(conn, expected_seq)
                control_info = None
            else:
                seq, journal_rows, control_info, v_errs = _verify_sqlite_v2(conn, expected_seq)
        except sqlite3.Error as exc:
            add_error("schema_invalid", f"Overenie schémy alebo denníka SQLite zlyhalo: {exc}")
            return result

        result["seq"] = seq
        result["last_seq"] = seq
        result["journal_rows"] = journal_rows
        result["control"] = control_info

        schema_codes = {
            "schema_missing_tables", "schema_missing_triggers",
            "schema_missing_receipt", "schema_missing_control",
        }
        has_schema_err = any(code in schema_codes for code, _ in v_errs)
        has_continuity_err = any(code not in schema_codes for code, _ in v_errs)
        for code, msg in v_errs:
            add_error(code, msg)

        if not has_schema_err:
            checks["schema"] = True
        if not has_schema_err and not has_continuity_err:
            checks["ledger_continuity"] = True

        conn.close()
        conn = None

        # Post-close check: verify immutable=1 created zero sidecars in stage_dir
        post_sidecars = _sidecars_in_dir(stage_dir)
        if post_sidecars:
            sidecars_found.extend(post_sidecars)
            checks["no_sidecars"] = False
            add_error(
                "staging_sidecar_created",
                f"Počas overenia vznikli nečakané sidecar súbory: {', '.join(post_sidecars)}",
            )
            return result

        # Re-check source has no sidecars added concurrently during verification
        post_src_sidecars = _sidecars_adjacent_to(bpath)
        if post_src_sidecars:
            sidecars_found.extend(post_src_sidecars)
            checks["no_sidecars"] = False
            add_error(
                "sidecar_present",
                f"Vedľa zálohy sa objavili neoverené sidecar súbory: {', '.join(post_src_sidecars)}",
            )
            return result

        result["ok"] = all(checks.values()) and not errors
        return result
    finally:
        if mem is not None:
            try:
                mem.close()
            except sqlite3.Error:
                pass
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        shutil.rmtree(stage_dir, ignore_errors=True)


# ------------------------------------------------------------------ create_verified_backup
def _materialize_online_backup(
    src_path: Path,
    dst_path: Path,
    *,
    busy_timeout_s: float,
    backup_pages: int,
) -> tuple[int, int, int, str]:
    """Snapshot `src_path` into a single self-contained SQLite file at `dst_path` with zero sidecars.

    Returns `(application_id, user_version, last_seq, journal_mode)`.
    """
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    timeout_ms = max(1, int(round(busy_timeout_s * 1000)))
    try:
        src_conn = sqlite3.connect(_uri(src_path, "ro"), uri=True, timeout=busy_timeout_s)
        src_conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")

        # Create empty target file with strict 0600 permissions before opening via SQLite.
        fd = os.open(dst_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.chmod(dst_path, 0o600)

        dst_conn = sqlite3.connect(
            _uri(dst_path, "rw"),
            uri=True,
            isolation_level=None,
            timeout=busy_timeout_s,
        )
        dst_conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        dst_conn.execute("PRAGMA synchronous = FULL")
        dst_conn.execute("PRAGMA foreign_keys = ON")

        _schema._copy_snapshot(src_conn, dst_conn, pages=backup_pages, busy_timeout_s=busy_timeout_s)
        src_conn.close()
        src_conn = None

        # Checkpoint any WAL pages copied from a live WAL source, then materialize to DELETE
        # journal mode so the standalone backup has zero -wal/-shm/-journal sidecars.
        jmode = str(dst_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if jmode == "wal":
            busy, log_frames, ckpt_frames = dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy or log_frames != ckpt_frames:
                raise BackupError(
                    "checkpoint_failed",
                    500,
                    f"WAL checkpoint zálohy zlyhal (busy={busy}, log={log_frames}, checkpointed={ckpt_frames})",
                )
        final_mode = str(dst_conn.execute("PRAGMA journal_mode = DELETE").fetchone()[0]).lower()
        if final_mode != "delete":
            raise BackupError(
                "journal_mode_failed",
                500,
                f"Nepodarilo sa prepnúť zálohu do bez-sidecar režimu DELETE (zostalo {final_mode})",
            )

        app_id = int(dst_conn.execute("PRAGMA application_id").fetchone()[0])
        user_version = int(dst_conn.execute("PRAGMA user_version").fetchone()[0])
        if app_id == DEMO_APP_ID:
            raise BackupError("demo_db_rejected", 422, "Demo databázu BetTrackera nemožno zálohovať ako produkčnú")
        if app_id != APP_ID or user_version not in (1, 2):
            raise BackupError(
                "invalid_source_db",
                422,
                f"Zdroj nie je osobná databáza BetTrackera v1/v2 (app_id={hex(app_id)}, user_version={user_version})",
            )
        if user_version == 1:
            last_seq = int(dst_conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger_log").fetchone()[0])
        else:
            last_seq = int(dst_conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])

        dst_conn.close()
        dst_conn = None

        os.chmod(dst_path, 0o600)
        _fsync_file(dst_path)

        leftover_sidecars = _sidecars_adjacent_to(dst_path)
        if leftover_sidecars:
            raise BackupError(
                "sidecar_present",
                500,
                f"Po materializácii zálohy zostali sidecar súbory: {', '.join(leftover_sidecars)}",
            )

        return app_id, user_version, last_seq, final_mode
    except BackupError:
        raise
    except sqlite3.Error as exc:
        raise BackupError("sqlite_backup_failed", 500, f"SQLite online záloha zlyhala: {exc}") from exc
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass


def create_verified_backup(
    db_path: str | Path,
    backup_dir: str | Path,
    *,
    retention: int | None = None,
    now_us: int | None = None,
    busy_timeout_s: float = DEFAULT_BUSY_TIMEOUT_S,
    backup_pages: int = DEFAULT_BACKUP_PAGES,
    create_dir: bool = True,
    scheduled: bool = False,
) -> dict[str, Any]:
    """Reserve and verify a NEW predeploy snapshot or ensure today's scheduled proof."""
    ts_us = _now_us(now_us)
    if retention is not None and (not _is_exact_int(retention) or retention != DEFAULT_RETENTION):
        raise BackupError("invalid_retention", 422, "Nastav BETTRACKER_BACKUP_RETENTION=3 (tri rôzne dni).")
    if type(scheduled) is not bool:
        raise BackupError("invalid_schedule", 422, "Neplatný režim zálohy")
    if (isinstance(busy_timeout_s, bool) or not isinstance(busy_timeout_s, (int, float))
            or not 0 < busy_timeout_s <= 2_147_483.647):
        raise BackupError("invalid_timeout", 422, "busy_timeout_s musí byť kladný čas v rozsahu SQLite")
    if not _is_exact_int(backup_pages) or backup_pages < -1 or backup_pages == 0:
        raise BackupError("invalid_backup_pages", 422, "backup_pages musí byť -1 alebo kladné celé číslo")

    with _locked_snapshot(db_path, backup_dir, ts_us, scheduled=scheduled, create_dir=create_dir,
                          busy_timeout_s=busy_timeout_s, backup_pages=backup_pages) as result:
        return result


def _backup_source(db_path, backup_dir):
    src = _reject_symlinks(Path(db_path), "Zdrojová DB")
    if not src.exists():
        raise BackupError("not_found", 404, f"Zdrojová databáza sa nenašla: {src.name}")
    src_stat = src.lstat()
    if not stat.S_ISREG(src_stat.st_mode) or src_stat.st_nlink != 1 or not _is_private_dir(src.parent.lstat()):
        raise BackupError("invalid_source_db", 422, "Vyžaduje sa samostatný súbor DB v súkromnom adresári.")
    if (_MANAGED.fullmatch(src.name) or _LEGACY_DAILY.fullmatch(src.name)
            or any(p.is_symlink() or p.exists() for p in (manifest_path_for(src), meta_path_for(src)))):
        raise BackupError("invalid_source_db", 422, "Ako zdroj je potrebná živá DB; zálohu nemožno predatovať.")
    dest = _reject_symlinks(Path(backup_dir))
    target, parent = dest.resolve(), src.parent.resolve()
    if target == parent or (dest.exists() and dest.samefile(src.parent)):
        raise BackupError("same_as_db_dir", 409, "Adresár záloh nesmie byť totožný s adresárom živej DB.")
    # Creating the destination must not occupy a still-missing state file or SQLite helper.
    reserved = (".lock", ".writer.lock", ".backup.lock", ".backup.json", ".sha256", ".meta.json",
                *SQLITE_SIDECAR_SUFFIXES)
    if any(target.is_relative_to(parent / (src.name + suffix)) for suffix in reserved):
        raise BackupError("invalid_path", 422, "Cieľ záloh koliduje s pomocným súborom živej DB.")
    return src, src_stat, dest


@contextmanager
def _locked_snapshot(db_path, backup_dir, ts_us, *, scheduled, create_dir=False, recheck_only=False,
                     busy_timeout_s=DEFAULT_BUSY_TIMEOUT_S, backup_pages=DEFAULT_BACKUP_PAGES):
    """Keep DB.lock → DB.backup.lock → destination until Ledger captures the stamp."""
    ts_us = _now_us(ts_us)
    src, src_stat, dest = _backup_source(db_path, backup_dir)
    with admission(src, dest, ts_us, scheduled=scheduled, recheck_only=recheck_only) as (proof, reserve):
        dest_dir = _ensure_private_backup_dir(dest, create=create_dir and proof is None)
        with locked_destination(dest_dir) as destination:
            if _incomplete_operation(dest_dir):
                raise BackupError("backup_incomplete", 409, "Nevyriešená publikácia alebo rotácia záloh.")
            if _sidecars_in_dir(dest_dir):
                raise BackupError("sidecar_present", 409, "Zálohy obsahujú neoverené SQLite sidecary.")
            confirm = None
            if proof is None:
                # First start after upgrade: old writers had no shared receipt.
                # Do not publish a second daily copy or adopt an unbound file.
                if scheduled:
                    start, _ = boundaries(ts_us, "day")
                    for created, p in _list_backup_candidates(dest_dir):
                        legacy = _LEGACY_DAILY.fullmatch(p.name)
                        if created >= start or (legacy and int(legacy[1]) >= start):
                            raise BackupError("backup_daily_limit", 409, "Dnešná záloha nemá spoločný doklad.")
                # The path names must still refer to the source we checked and the
                # private directory we actually locked. No charge until this point.
                _, source, _ = _backup_source(src, dest_dir)
                directory = dest_dir.lstat()
                if (not os.path.samestat(src_stat, source) or not _is_private_dir(directory)
                        or [directory.st_dev, directory.st_ino] != destination):
                    raise BackupError("backup_busy", 409, "Zdroj alebo cieľ sa počas prípravy zmenil.")
                confirm = reserve()
                result = _publish_snapshot(src, dest_dir, ts_us, busy_timeout_s, backup_pages)
                proof = {"created_us": ts_us, "filename": result["filename"], "sha256": result["sha256"],
                         "device": src_stat.st_dev, "inode": src_stat.st_ino, "destination": destination}
            # Recheck the whole directory and the exact receipt, including
            # metadata. A stale/foreign latest file can never stand in for it.
            if proof["destination"] != destination or not _MANAGED.fullmatch(proof["filename"]):
                raise BackupError("backup_verification_failed", 409, "Cieľ zálohy nezodpovedá dokladu.")
            target = dest_dir / proof["filename"]
            stamp = _artifact_stamp(target)
            latest = verify_latest_backup(dest_dir, now_us=ts_us)
            source = src.lstat()
            directory = dest_dir.lstat()
            if (not latest["ok"] or latest["filename"] != proof.get("filename")
                    or latest["sha256"] != proof.get("sha256")
                    or [directory.st_dev, directory.st_ino] != destination
                    or (source.st_dev, source.st_ino) != (proof.get("device"), proof.get("inode"))
                    or _managed_time(target, latest, src) != proof["created_us"]
                    or _artifact_stamp(target) != stamp):
                raise BackupError("backup_verification_failed", 409, "Posledná záloha nezodpovedá overenému pokusu.")
            if confirm is None:
                yield dict(latest, verified=True, created=False, created_us=proof["created_us"], pruned=None)
                return
            confirm(proof)
            result["created"] = True
            result["pruned"] = _retention(dest_dir, ts_us, source=src, version=result["schema_version"], new=result)
            yield result


def _publish_snapshot(src, dest_dir, ts_us, busy_timeout_s, backup_pages):
    """Verify staged and published files, then publish the metadata last."""
    stage_dir = Path(tempfile.mkdtemp(prefix=".bt-backup-", dir=dest_dir))
    os.chmod(stage_dir, 0o700)
    published_files: list[Path] = []
    try:
        staged_tmp = stage_dir / "snapshot.sqlite3"
        app_id, user_version, last_seq, final_mode = _materialize_online_backup(
            src,
            staged_tmp,
            busy_timeout_s=float(busy_timeout_s),
            backup_pages=backup_pages,
        )

        sha256 = _file_sha256(staged_tmp)
        size_bytes = staged_tmp.stat().st_size
        created_at = _iso_utc(ts_us)
        filename = f"bettracker-{_compact_utc(ts_us)}-seq{last_seq}-{uuid.uuid4().hex[:8]}.sqlite3"

        staged_db = stage_dir / filename
        os.rename(staged_tmp, staged_db)

        manifest_data = {
            "application_id": app_id,
            "created_at": created_at,
            "created_us": ts_us,
            "last_seq": last_seq,
            "schema_version": user_version,
            "seq": last_seq,
            "sha256": sha256,
            "size": size_bytes,
            "size_bytes": size_bytes,
            "user_version": user_version,
        }
        staged_manifest = manifest_path_for(staged_db)
        fd = os.open(staged_manifest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (_json(manifest_data) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(staged_manifest, 0o600)

        # Pre-publish restore verification: corrupt or invalid snapshot NEVER lands in backup_dir.
        pre_verify = verify_backup(staged_db, manifest_path=staged_manifest, now_us=ts_us)
        if not pre_verify["ok"]:
            raise BackupError(
                "backup_verification_failed",
                409,
                "Overenie zálohy pred publikovaním zlyhalo: " + "; ".join(pre_verify["errors"]),
                verify_result=pre_verify,
            )

        target_db = dest_dir / filename
        target_manifest = manifest_path_for(target_db)
        target_meta = meta_path_for(target_db)

        _publish_no_clobber(staged_db, target_db)
        published_files.append(target_db)
        _publish_no_clobber(staged_manifest, target_manifest)
        published_files.append(target_manifest)

        # Post-publish restore verification on final paths before marking backup verified.
        post_verify = verify_backup(target_db, manifest_path=target_manifest, now_us=ts_us)
        if not post_verify["ok"]:
            raise BackupError(
                "backup_verification_failed",
                409,
                "Overenie publikovanej zálohy zlyhalo: " + "; ".join(post_verify["errors"]),
                verify_result=post_verify,
            )

        origin = src.lstat()
        meta_payload = {
            "format_version": META_FORMAT_VERSION,
            "filename": filename,
            "backup_path": str(target_db),
            "manifest_path": str(target_manifest),
            "created_at": created_at,
            "created_us": ts_us,
            "verified": True,
            "verified_at": post_verify["verified_at"],
            "verified_at_us": post_verify["verified_at_us"],
            "sha256": sha256,
            "sha256_prefix": sha256[:12],
            "size_bytes": size_bytes,
            "seq": last_seq,
            "last_seq": last_seq,
            "schema_version": user_version,
            "application_id": app_id,
            "source_db_name": src.name,
            "source_identity": [origin.st_dev, origin.st_ino],
            "journal_mode": final_mode,
            "verify_result": post_verify,
        }
        staged_meta = meta_path_for(staged_db)
        fd = os.open(staged_meta, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (_json(meta_payload) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(staged_meta, 0o600)
        _publish_no_clobber(staged_meta, target_meta)
        published_files.append(target_meta)

        # Publication succeeded; prevent rollback cleanup of published artifacts.
        published_files.clear()

        return {
            "ok": True,
            "backup_path": str(target_db),
            "manifest_path": str(target_manifest),
            "meta_path": str(target_meta),
            "filename": filename,
            "timestamp": created_at,
            "created_at": created_at,
            "created_us": ts_us,
            "seq": last_seq,
            "last_seq": last_seq,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "sha256_prefix": sha256[:12],
            "schema_version": user_version,
            "application_id": app_id,
            "journal_mode": final_mode,
            "verified": True,
            "verify_result": post_verify,
        }
    except BaseException:
        for pub in reversed(published_files):
            try:
                pub.unlink(missing_ok=True)
            except OSError:
                pass
        if published_files:
            try:
                _fsync_dir(dest_dir)
            except OSError:
                pass
        raise
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


# ------------------------------------------------------------------ discovery & metadata helpers
def _read_optional_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read optional JSON file without following symlinks. Returns (dict|None, error|None)."""
    if not (path.exists() or path.is_symlink()):
        return None, None
    if path.is_symlink():
        return None, f"Súbor {path.name} nesmie byť symlink"
    if not path.is_file():
        return None, f"Súbor {path.name} nie je regulárny súbor"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, f"Súbor {path.name} je nečitateľný JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"Súbor {path.name} musí byť JSON objekt"
    return data, None


def _candidate_created_us(backup_file: Path) -> int:
    """Resolve backup creation timestamp (µs) preferring manifest/meta `created_us`, else mtime."""
    manifest, _ = _read_optional_json(manifest_path_for(backup_file))
    if manifest is not None and _is_exact_int(manifest.get("created_us")) and manifest["created_us"] >= 0:
        return int(manifest["created_us"])
    meta, _ = _read_optional_json(meta_path_for(backup_file))
    if meta is not None and _is_exact_int(meta.get("created_us")) and meta["created_us"] >= 0:
        return int(meta["created_us"])
    try:
        return int(backup_file.lstat().st_mtime_ns // 1000)
    except OSError:
        return 0


def _list_backup_candidates(backup_dir: Path) -> list[tuple[int, Path]]:
    """List candidate `.sqlite3`/`.sqlite` files in `backup_dir` sorted newest-first."""
    items: list[tuple[int, Path]] = []
    for entry in backup_dir.iterdir():
        name = entry.name
        if name.startswith("."):
            continue
        if name.endswith(BACKUP_SUFFIXES):
            items.append((_candidate_created_us(entry), entry))
    items.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    return items


def _check_meta_consistency(backup_file: Path, verify_res: dict[str, Any]) -> list[tuple[str, str]]:
    """Check optional `.meta.json` consistency against a verified backup result."""
    mpath = meta_path_for(backup_file)
    meta, read_err = _read_optional_json(mpath)
    if read_err is not None:
        return [("meta_invalid", read_err)]
    if meta is None:
        if _MANAGED.fullmatch(backup_file.name):
            return [("meta_invalid", "Chýbajú metadata dokončenej zálohy.")]
        if _LEGACY_DAILY.fullmatch(backup_file.name) and _managed_time(backup_file, verify_res, None) is None:
            return [("meta_mismatch", "Historickú dennú zálohu nemožno priradiť k jej dňu.")]
        return []
    errs: list[tuple[str, str]] = []
    if meta.get("verified") is not True:
        errs.append(("meta_marked_failed", f"Metadata zálohy {mpath.name} označujú zálohu ako neoverenú"))
    if meta.get("sha256") is not None and meta.get("sha256") != verify_res["sha256"]:
        errs.append(("meta_mismatch", f"SHA-256 v {mpath.name} nesedí so zálohou"))
    if meta.get("last_seq") is not None and meta.get("last_seq") != verify_res["last_seq"]:
        errs.append(("meta_mismatch", f"last_seq v {mpath.name} nesedí so zálohou"))
    if meta.get("size_bytes") is not None and meta.get("size_bytes") != verify_res["size_bytes"]:
        errs.append(("meta_mismatch", f"size_bytes v {mpath.name} nesedí so zálohou"))
    if _MANAGED.fullmatch(backup_file.name) and _managed_time(backup_file, verify_res, None) is None:
        errs.append(("meta_mismatch", "Čas, názov alebo metadata zálohy nesedia s manifestom."))
    return errs


def _managed_time(path: Path, verified: dict, source: Path | None) -> int | None:
    """Only recognize complete, private artifacts published by our two writers."""
    manifest_path = manifest_path_for(path)
    if not _is_private_file(manifest_path.lstat()):
        return None
    legacy = _LEGACY_DAILY.fullmatch(path.name)
    if legacy and verified["schema_version"] == 2:
        # Older Ledger filenames encoded the local midnight, not the copy time.
        # A touched or moved timestamp outside that day is ambiguous: leave it alone.
        ts = path.lstat().st_mtime_ns // 1000
        if boundaries(ts, "day")[0] == int(legacy[1]) and not meta_path_for(path).exists():
            return ts
        return None
    if not _MANAGED.fullmatch(path.name):
        return None
    meta, _ = _read_optional_json(meta_path_for(path))
    manifest, _ = _read_optional_json(manifest_path)
    if not meta or not manifest or not _is_private_file(meta_path_for(path).lstat()):
        return None
    ts = manifest.get("created_us")
    if not _is_exact_int(ts) or not 0 <= ts < 253402300799000000:
        return None
    version = meta.get("format_version")
    if not _is_exact_int(version) or version not in (1, META_FORMAT_VERSION):
        return None
    if version == META_FORMAT_VERSION:
        identity = meta.get("source_identity")
        if not isinstance(identity, list) or len(identity) != 2 or not all(map(_is_exact_int, identity)):
            return None
        if source is not None:
            st = source.lstat()
            if identity != [st.st_dev, st.st_ino]:
                return None
    if (meta.get("filename") != path.name or meta.get("verified") is not True
            or meta.get("created_us") != ts or meta.get("created_at") != _iso_utc(ts)
            or manifest.get("created_at") != _iso_utc(ts)
            or not path.name.startswith(f"bettracker-{_compact_utc(ts)}-seq{verified['seq']}-")
            or (source is not None and meta.get("source_db_name") != source.name)
            or any(meta.get(k) != verified[k] for k in ("sha256", "size_bytes", "schema_version", "last_seq"))):
        return None
    return ts


def _lightweight_verified_check(backup_file: Path) -> bool:
    """Fast structural check for older backups when counting total_verified_count without hashing all."""
    if backup_file.is_symlink() or not backup_file.is_file():
        return False
    if _sidecars_adjacent_to(backup_file):
        return False
    manifest, m_errs = _parse_and_validate_manifest(manifest_path_for(backup_file), expected_schema_version=None)
    if m_errs or manifest is None:
        return False
    try:
        st = backup_file.lstat()
        if not _is_private_file(st) or st.st_size != manifest["size"]:
            return False
    except OSError:
        return False
    meta, read_err = _read_optional_json(meta_path_for(backup_file))
    if read_err is not None:
        return False
    if meta is not None:
        if meta.get("verified") is not True:
            return False
        if meta.get("sha256") != manifest["sha256"] or meta.get("last_seq") != manifest["last_seq"]:
            return False
    return True


def _remediation_item(code: str, title: str, detail: str, command: str | None = None) -> dict[str, Any]:
    return {"code": code, "title": title, "detail": detail, "command": command}


# ------------------------------------------------------------------ inspect_backup_readiness
def inspect_backup_readiness(
    backup_dir: str | Path | None,
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    now_us: int | None = None,
    db_path: str | Path | None = None,
    require_private_perms: bool = True,
    verify_all: bool = False,
) -> dict[str, Any]:
    """Read-only backup readiness inspection for Readiness Center and UI metadata.

    Never mutates `backup_dir` and never weakens safety requirements. Always runs full
    `verify_backup()` (manifest + zero sidecars + isolated `immutable=1` restore check) on the
    latest backup candidate so tampered files or rogue `-wal`/`-shm`/`-journal` sidecars are
    immediately detected and reported.
    """
    checked_us = _now_us(now_us)
    if isinstance(max_age_hours, bool) or not isinstance(max_age_hours, (int, float)) \
            or not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise BackupError("invalid_max_age", 422, "max_age_hours musí byť kladné konečné číslo")
    max_age_us = int(round(float(max_age_hours) * 3600 * 1_000_000))

    bdir_str = str(backup_dir) if backup_dir is not None else None
    result: dict[str, Any] = {
        "status": "unconfigured",
        "ready": False,
        "configured": backup_dir is not None,
        "mode": "MANUAL",
        "mode_eligibility": "manual_facts_only",
        "mode_label": "MANUAL_FACTS_ONLY",
        "exposure_unlocked": False,
        "verified": False,
        "automated_betting": False,
        "backup_dir": bdir_str,
        "backup_dir_status": "not_configured",
        "backup_dir_ok": False,
        "max_age_hours": float(max_age_hours),
        "checked_at": _iso_utc(checked_us),
        "checked_at_us": checked_us,
        "latest_verified_backup": None,
        "latest_filename": None,
        "latest_verified_path": None,
        "timestamp": None,
        "timestamp_us": None,
        "verified_at": None,
        "verified_at_us": None,
        "age_seconds": None,
        "seq": None,
        "last_seq": None,
        "size_bytes": None,
        "sha256": None,
        "sha256_prefix": None,
        "schema_version": None,
        "latest_backup": None,
        "last_verify_ok": False,
        "verify_status": "missing",
        "verify_error": None,
        "last_verify_result": None,
        "last_verify_errors": [],
        "history_failures": [],
        "errors": [],
        "error_codes": [],
        "total_backup_count": 0,
        "total_verified_count": 0,
        "verified_count": 0,
        "remediation": [],
    }

    def add_error(code: str, msg: str) -> None:
        if code not in result["error_codes"]:
            result["error_codes"].append(code)
        result["errors"].append(msg)

    # Case 1: --bettracker-backups not configured
    if backup_dir is None:
        add_error(
            "backup_dir_not_configured",
            "Parameter --bettracker-backups nie je nastavený; povolená je iba evidencia známych faktov.",
        )
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [
            _remediation_item(
                "configure_backup_dir",
                "Priprav súkromný adresár záloh mimo adresára DB",
                "Vytvor adresár 0700 (ideálne na samostatnom šifrovanom úložisku mimo adresára DB).",
                "install -d -m 0700 -o surebet-server -g surebet-server /var/lib/surebet-server/bettracker-backups",
            ),
            _remediation_item(
                "run_initial_backup",
                "Vytvor a over prvú zálohu BetTrackera",
                "Spusť ručne overenú zálohu a zapni denný systemd časovač.",
                "surebet-bettracker-backup backup && systemctl enable --now surebet-server-bettracker-backup.timer",
            ),
            _remediation_item(
                "pass_inspector_flag",
                "Zapni --bettracker-backups v Inspectore",
                "Pridaj --bettracker-backups <ADRESÁR> do konfigurácie Inspectora a reštartuj iba Inspector.",
                None,
            ),
        ]
        return result

    bdir = Path(backup_dir)
    # Case 2: Symlink rejection
    bad_sym = _find_symlink_component(bdir)
    if bad_sym is not None:
        result["status"] = "insecure_dir"
        result["backup_dir_status"] = "symlink"
        result["verify_status"] = "failed"
        add_error("symlink_rejected", f"Adresár záloh nesmie byť ani obsahovať symlink: {bad_sym}")
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [
            _remediation_item(
                "replace_symlink_dir",
                "Použi skutočný adresár bez symlinkov",
                "Nahraď cestu záloh reálnym adresárom 0700 vo vlastníctve služby surebet-server.",
                None,
            )
        ]
        return result

    # Case 3: Missing directory
    if not bdir.exists():
        result["status"] = "missing_dir"
        result["backup_dir_status"] = "missing"
        result["verify_status"] = "missing"
        add_error("backup_dir_missing", f"Adresár záloh neexistuje: {bdir}")
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [
            _remediation_item(
                "create_backup_dir",
                "Vytvor súkromný adresár záloh (0700)",
                "Skontroluj pripojenie cieľového disku a vytvor adresár s právami presne 0700.",
                f"install -d -m 0700 -o surebet-server -g surebet-server {bdir}",
            ),
            _remediation_item(
                "run_backup",
                "Spusť prvú overenú zálohu",
                "Po vytvorení adresára spusti overenú zálohu a kontrolu obnovy.",
                "surebet-bettracker-backup backup",
            ),
        ]
        return result

    if not bdir.is_dir():
        result["status"] = "insecure_dir"
        result["backup_dir_status"] = "not_a_directory"
        result["verify_status"] = "failed"
        add_error("backup_dir_not_a_directory", f"Cesta záloh nie je adresár: {bdir}")
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [
            _remediation_item(
                "fix_backup_dir_type",
                "Nastav platný adresár záloh",
                "Parameter --bettracker-backups musí ukazovať na súkromný adresár (0700), nie na súbor.",
                None,
            )
        ]
        return result

    # Case 4: Permissions & ownership check (matches Ledger.daily_backup)
    st = bdir.lstat()
    if require_private_perms and not _is_private_dir(st):
        result["status"] = "insecure_dir"
        result["backup_dir_status"] = "insecure_permissions"
        result["verify_status"] = "failed"
        add_error(
            "insecure_permissions",
            f"Adresár záloh {bdir} musí mať práva presne 0700 a patriť aktuálnemu používateľovi "
            f"(aktuálne {oct(stat.S_IMODE(st.st_mode))}).",
        )
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [
            _remediation_item(
                "chmod_backup_dir",
                "Oprav vlastníka a práva adresára záloh na 0700",
                "BetTracker odmieta zapisovať ani dôverovať zálohám v adresári s voľnejšími právami.",
                f"chmod 0700 {bdir}",
            )
        ]
        return result

    # Case 5: Same directory as live DB check
    if db_path is not None:
        db_parent = Path(db_path).parent
        if db_parent.exists() and bdir.samefile(db_parent):
            result["status"] = "insecure_dir"
            result["backup_dir_status"] = "same_as_db_dir"
            result["verify_status"] = "failed"
            add_error(
                "same_as_db_dir",
                "Adresár záloh nesmie byť zhodný s adresárom živej databázy BetTrackera.",
            )
            result["verify_error"] = result["errors"][0]
            result["remediation"] = [
                _remediation_item(
                    "separate_backup_dir",
                    "Oddeľ adresár záloh od adresára DB",
                    "Presuň --bettracker-backups do samostatného adresára (ideálne na nezávislý šifrovaný disk).",
                    None,
                )
            ]
            return result

    result["backup_dir_status"] = "ok"
    result["backup_dir_ok"] = True
    if _incomplete_operation(bdir):
        result.update(status="failed", verify_status="failed")
        add_error("backup_incomplete", "Nedokončená publikácia alebo rotácia záloh. Zachovaj všetky súbory.")
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [_remediation_item(
            "inspect_interrupted_backup", "Zastav nasadenie a skontroluj priebeh zálohy",
            "Po ukončení zápisov porovnaj celý adresár a dočasné súbory s nezávislým archívom.")]
        return result

    # Scan backup candidates & orphan SQLite sidecars
    candidates = _list_backup_candidates(bdir)
    result["total_backup_count"] = len(candidates)

    dir_sidecars = _sidecars_in_dir(bdir)
    if candidates:
        known_latest_sidecars = {
            f"{candidates[0][1].name}{suf}" for suf in SQLITE_SIDECAR_SUFFIXES
        }
        orphan_sidecars = [s for s in dir_sidecars if s not in known_latest_sidecars]
    else:
        orphan_sidecars = dir_sidecars

    # Case 6: Empty directory
    if not candidates:
        if orphan_sidecars:
            result["status"] = "failed"
            result["verify_status"] = "failed"
            add_error(
                "orphan_sidecar_present",
                f"V adresári záloh sa nachádzajú neoverené SQLite sidecary bez zálohy: {', '.join(orphan_sidecars)}",
            )
            result["verify_error"] = result["errors"][0]
            result["remediation"] = [
                _remediation_item(
                    "clean_orphan_sidecars",
                    "Zachovaj vedľajšie SQLite súbory na preverenie",
                    "Adresár záloh smie obsahovať iba overené zálohy bez -wal/-shm/-journal súborov.",
                    f"ls -la {bdir}",
                ),
                _remediation_item(
                    "run_backup",
                    "Vytvor čerstvú overenú zálohu",
                    "Po vyčistení adresára spusti overenú zálohu.",
                    "surebet-bettracker-backup backup",
                ),
            ]
            return result

        result["status"] = "empty"
        result["verify_status"] = "missing"
        add_error("no_backups_found", f"V adresári záloh sa nenašla žiadna záloha BetTrackera: {bdir}")
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [
            _remediation_item(
                "run_first_backup",
                "Vytvor a over prvú zálohu BetTrackera",
                "Spusť príkaz zálohy a over, že obnova cez immutable=1 prejde bez chýb.",
                "surebet-bettracker-backup backup",
            ),
            _remediation_item(
                "enable_backup_timer",
                "Zapni denný časovač zálohovania",
                "Povoľ systemd timer pre pravidelnú dennú zálohu a kontrolu obnoviteľnosti.",
                "systemctl enable --now surebet-server-bettracker-backup.timer",
            ),
        ]
        return result

    # Case 7: Verify newest backup strictly (always full verify_backup with immutable=1)
    latest_created_us, latest_path = candidates[0]
    result["latest_backup"] = latest_path.name

    latest_verify = verify_backup(latest_path, now_us=checked_us)
    meta_errs = _check_meta_consistency(latest_path, latest_verify) if latest_verify["ok"] else []
    if latest_created_us > checked_us:
        meta_errs.append(("backup_in_future", "Záloha má čas v budúcnosti; skontroluj hodiny."))
    latest_ok = bool(latest_verify["ok"]) and not meta_errs and not orphan_sidecars

    result["last_verify_result"] = latest_verify
    result["last_verify_ok"] = latest_ok
    result["verified_at"] = latest_verify["verified_at"]
    result["verified_at_us"] = latest_verify["verified_at_us"]

    latest_errors: list[str] = list(latest_verify["errors"])
    latest_error_codes: list[str] = list(latest_verify["error_codes"])
    for code, msg in meta_errs:
        if code not in latest_error_codes:
            latest_error_codes.append(code)
        latest_errors.append(msg)
    if orphan_sidecars:
        if "orphan_sidecar_present" not in latest_error_codes:
            latest_error_codes.append("orphan_sidecar_present")
        latest_errors.append(
            f"V adresári záloh existujú neoverené vedľajšie SQLite súbory: {', '.join(orphan_sidecars)}"
        )
    result["last_verify_errors"] = list(latest_errors)

    # Find latest verified backup and total_verified_count
    verified_count = int(latest_ok)
    latest_verified_tuple = (latest_created_us, latest_path, latest_verify) if latest_ok else None
    for created, candidate in candidates[1:]:
        if not verify_all and latest_verified_tuple is not None:
            verified_count += int(_lightweight_verified_check(candidate))
            continue
        vr = verify_backup(candidate, now_us=checked_us)
        codes = list(vr["error_codes"])
        if vr["ok"]:
            codes.extend(code for code, _ in _check_meta_consistency(candidate, vr))
        if created > checked_us:
            codes.append("backup_in_future")
        if vr["ok"] and not codes:
            verified_count += 1
            if latest_verified_tuple is None:
                latest_verified_tuple = (created, candidate, vr)
        elif verify_all:
            # Only known artifact names and stable codes belong in diagnostics.
            known = _MANAGED.fullmatch(candidate.name) or _LEGACY_DAILY.fullmatch(candidate.name)
            result["history_failures"].append({
                "filename": candidate.name if known else None,
                "error_codes": sorted(set(codes)),
            })

    result["total_verified_count"] = verified_count
    result["verified_count"] = verified_count

    if latest_verified_tuple is not None:
        lv_created_us, lv_path, lv_verify = latest_verified_tuple
        lv_age_s = max(0, (checked_us - lv_created_us) // 1_000_000)
        result["latest_verified_backup"] = lv_path.name
        result["latest_filename"] = lv_path.name
        result["latest_verified_path"] = str(lv_path)
        result["timestamp"] = _iso_utc(lv_created_us)
        result["timestamp_us"] = lv_created_us
        result["age_seconds"] = lv_age_s
        result["seq"] = lv_verify["seq"]
        result["last_seq"] = lv_verify["last_seq"]
        result["size_bytes"] = lv_verify["size_bytes"]
        result["sha256"] = lv_verify["sha256"]
        result["sha256_prefix"] = lv_verify["sha256_prefix"]
        result["schema_version"] = lv_verify["schema_version"]
    else:
        result["latest_filename"] = latest_path.name

    if result["history_failures"]:
        result.update(last_verify_ok=False, status="failed", verify_status="failed")
        add_error("history_verification_failed", "Niektorá zo starších záloh neprešla úplnou kontrolou.")
        result["verify_error"] = result["errors"][0]
        result["remediation"].append(_remediation_item(
            "diagnose_backup_history", "Prever staršie zálohy uvedené v history_failures",
            "Zachovaj súbory aj manifesty. Porovnaj ich s nezávislým archívom a zopakuj úplnú kontrolu."))
        if latest_ok:
            return result

    # Never hide a broken/tampered latest backup.
    if not latest_ok:
        result["status"] = "failed"
        result["verify_status"] = "failed"
        for code in latest_error_codes:
            if code not in result["error_codes"]:
                result["error_codes"].append(code)
        result["errors"].extend(latest_errors)
        result["verify_error"] = result["errors"][0] if result["errors"] else "Overenie poslednej zálohy zlyhalo"
        result["remediation"].append(
            _remediation_item(
                "diagnose_failed_backup",
                "Diagnostikuj zlyhanie overenia poslednej zálohy",
                "Over poslednú zálohu a jej manifest; nikdy neoslabuj kontrolu SHA-256 ani sidecarov.",
            ))
        if "sidecar_present" in result["error_codes"] or "orphan_sidecar_present" in result["error_codes"]:
            result["remediation"].append(
                _remediation_item(
                    "remove_unverified_sidecars",
                    "Prever pôvod súborov -wal/-shm/-journal",
                    "Nič nemaž. Iba preukázateľne neaktívne pomocné súbory záloh odlož do karantény.",
                )
            )
        return result

    # Latest backup verified cleanly; now check freshness against max_age_hours
    age_us = checked_us - latest_created_us
    if age_us > max_age_us:
        age_hours = age_us / 3_600_000_000
        result["status"] = "stale"
        result["verify_status"] = "stale"
        add_error(
            "backup_stale",
            f"Posledná overená záloha je zastaraná ({age_hours:.1f} h > limit {max_age_hours:g} h).",
        )
        result["verify_error"] = result["errors"][0]
        result["remediation"] = [
            _remediation_item(
                "run_fresh_backup",
                "Vytvor čerstvú overenú zálohu",
                f"Posledná záloha presiahla limit {max_age_hours:g} h; nová expozícia ostáva zablokovaná.",
                "surebet-bettracker-backup backup",
            ),
            _remediation_item(
                "check_backup_timer",
                "Skontroluj denný systemd časovač záloh",
                "Over, prečo posledný plánovaný beh zálohy neprebehol alebo zlyhal.",
                "systemctl status surebet-server-bettracker-backup.timer && "
                "journalctl -u surebet-server-bettracker-backup.service -n 50 --no-pager",
            ),
        ]
        return result

    # Healthy verified fresh backup!
    result["status"] = "healthy"
    result["ready"] = True
    result["verified"] = True
    result["verify_status"] = "ok"
    result["mode_eligibility"] = "manual_backup_verified"
    result["mode_label"] = "MANUAL_BACKUP_VERIFIED"
    result["exposure_unlocked"] = True
    result["remediation"] = []
    return result


# ------------------------------------------------------------------ verify_latest_backup & prune_backups
def verify_latest_backup(
    backup_dir: str | Path,
    *,
    now_us: int | None = None,
) -> dict[str, Any]:
    """Locate the newest backup file in a private `backup_dir` and run `verify_backup()` on it."""
    checked_us = _now_us(now_us)
    bdir = Path(backup_dir)

    def failed(code: str, msg: str, sidecars: list[str] | None = None) -> dict[str, Any]:
        return {
            "ok": False,
            "backup_path": str(bdir),
            "filename": None,
            "manifest_path": None,
            "verified_at": _iso_utc(checked_us),
            "verified_at_us": checked_us,
            "sha256": None,
            "sha256_prefix": None,
            "expected_sha256": None,
            "size_bytes": None,
            "schema_version": None,
            "application_id": None,
            "seq": None,
            "last_seq": None,
            "journal_rows": None,
            "immutable_open": False,
            "sidecars_found": sidecars or [],
            "checks": {
                "path": False,
                "no_sidecars": sidecars == [],
                "manifest": False,
                "size": False,
                "sha256": False,
                "restore_stage": False,
                "sqlite_integrity": False,
                "foreign_keys": False,
                "schema": False,
                "ledger_continuity": False,
            },
            "error_codes": [code],
            "errors": [msg],
            "control": None,
        }

    if _find_symlink_component(bdir) is not None or not bdir.exists() or not bdir.is_dir():
        return failed("backup_dir_invalid", f"Adresár záloh nie je dostupný alebo platný: {bdir}")
    st = bdir.lstat()
    if not _is_private_dir(st):
        return failed(
            "insecure_permissions",
            f"Adresár záloh {bdir} musí mať práva presne 0700 a patriť aktuálnemu používateľovi "
            f"(aktuálne {oct(stat.S_IMODE(st.st_mode))}).",
        )
    if _incomplete_operation(bdir):
        return failed("backup_incomplete", "Nedokončená publikácia alebo rotácia záloh.")
    candidates = _list_backup_candidates(bdir)
    if not candidates:
        return failed(
            "no_backups_found",
            f"V adresári záloh sa nenašla žiadna záloha: {bdir}",
            _sidecars_in_dir(bdir),
        )
    latest_us, latest_path = candidates[0]
    res = verify_backup(latest_path, now_us=checked_us)
    meta_errs = _check_meta_consistency(latest_path, res) if res["ok"] else []
    if latest_us > checked_us:
        meta_errs.append(("backup_in_future", "Záloha má čas v budúcnosti; skontroluj hodiny."))
    for code, msg in meta_errs:
        if code not in res["error_codes"]:
            res["error_codes"].append(code)
        res["errors"].append(msg)

    known_latest_sidecars = {f"{latest_path.name}{suf}" for suf in SQLITE_SIDECAR_SUFFIXES}
    orphan_sidecars = [s for s in _sidecars_in_dir(bdir) if s not in known_latest_sidecars]
    if orphan_sidecars:
        for sidecar_name in orphan_sidecars:
            if sidecar_name not in res["sidecars_found"]:
                res["sidecars_found"].append(sidecar_name)
        res["checks"]["no_sidecars"] = False
        if "orphan_sidecar_present" not in res["error_codes"]:
            res["error_codes"].append("orphan_sidecar_present")
        res["errors"].append(
            f"V adresári záloh existujú neoverené vedľajšie SQLite súbory: {', '.join(orphan_sidecars)}"
        )

    if meta_errs or orphan_sidecars:
        res["ok"] = False
    return res


def prune_backups(
    backup_dir: str | Path,
    *,
    keep: int = DEFAULT_RETENTION,
    dry_run: bool = False,
    db_path: str | Path | None = None,
    now_us: int | None = None,
) -> dict[str, Any]:
    """Standalone inspection cannot authorize deletion."""
    if not _is_exact_int(keep) or keep != DEFAULT_RETENTION:
        raise BackupError("invalid_retention", 422, "Retencia vyžaduje tri rôzne dni.")
    if not dry_run:
        raise BackupError("new_backup_required", 409, "Samostatne je povolené iba prune --dry-run.")
    if not db_path:
        raise BackupError("invalid_source_db", 422, "Náhľad vyžaduje --db alebo BETTRACKER_DB.")
    source, info, dest = _backup_source(db_path, backup_dir)
    bdir = _ensure_private_backup_dir(dest, create=False)
    with locked_destination(bdir, read_only=True):
        if _incomplete_operation(bdir) or _sidecars_in_dir(bdir):
            raise BackupError("prune_blocked", 409, "Pred náhľadom prever nedokončené zálohy a sidecary.")
        # Inspect only the two schema identifiers. Opening a standalone WAL
        # header with ordinary mode=ro would create sidecars during dry-run.
        sidecars = _sidecars_adjacent_to(source)
        if sidecars and sidecars != [source.name + "-wal", source.name + "-shm"]:
            raise BackupError("prune_blocked", 409, "Nejednoznačný stav WAL zdrojovej DB.")
        try:
            uri = _uri(source, "ro") if sidecars else _immutable_ro_uri(source)
            with closing(sqlite3.connect(uri, uri=True)) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                app_id = db.execute("PRAGMA application_id").fetchone()[0]
        except sqlite3.Error as exc:
            raise BackupError("invalid_source_db", 422, "Zdrojovú DB nemožno overiť.") from exc
        after = source.lstat()
        if (app_id != APP_ID or version not in (1, 2) or not os.path.samestat(info, after)
                or sidecars != _sidecars_adjacent_to(source)
                or (not sidecars and info.st_ctime_ns != after.st_ctime_ns)):
            raise BackupError("invalid_source_db", 422, "Neplatná alebo vymenená zdrojová DB.")
        return _retention(bdir, _now_us(now_us), source=source, version=version)


def _artifact_stamp(path: Path):
    stamp = []
    for artifact in (path, manifest_path_for(path), meta_path_for(path)):
        try:
            st = artifact.lstat()
        except FileNotFoundError:
            stamp.append(None)
        else:
            stamp.append((st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink))
    return tuple(stamp)


def _retire(bdir: Path, pruned: list[Path]):
    """Keep a durable second name for every file until the entire removal succeeds."""
    stage = Path(tempfile.mkdtemp(prefix=".bt-retire-", dir=bdir))
    links = []
    removed = []

    def finish():
        for link in links:
            link.unlink()
        stage.rmdir()
        _fsync_dir(bdir)

    try:
        for path in pruned:
            artifacts = [manifest_path_for(path), path]
            if _MANAGED.fullmatch(path.name):
                artifacts.insert(0, meta_path_for(path))
            for artifact in artifacts:
                link = stage / artifact.name
                os.link(artifact, link, follow_symlinks=False)
                links.append(link)
        _fsync_dir(stage)
        _fsync_dir(bdir)
        for link in links:
            original = bdir / link.name
            if not os.path.samestat(link.lstat(), original.lstat()):
                raise OSError("artifact changed")
            original.unlink()
            removed.append(link)
        _fsync_dir(bdir)
    except OSError as exc:
        # Never overwrite a concurrent replacement. An interrupted or failed
        # rollback leaves the private stage in place and blocks further writes.
        for link in removed:
            os.link(link, bdir / link.name, follow_symlinks=False)
        _fsync_dir(bdir)
        finish()
        raise BackupError("prune_failed", 500, "Rotácia zlyhala; pôvodné zálohy ostali zachované.") from exc
    finish()


def _retention(bdir: Path, checked_us: int, *, source: Path, version: int, new=None):
    """Newest fully verified snapshot per Bratislava day; never rotate foreign files."""
    days = set()
    kept: list[Path] = []
    pruned: list[Path] = []
    unverified_paths: list[Path] = []
    stamps = {}
    candidates = _list_backup_candidates(bdir)
    source_stat, dir_stat = source.lstat(), bdir.lstat()
    for created, p in candidates:
        stamp = _artifact_stamp(p)
        vr = verify_backup(p, now_us=checked_us)
        if (not vr["ok"] or _check_meta_consistency(p, vr) or created > checked_us
                or _managed_time(p, vr, source) != created
                or p.samefile(source) or vr["schema_version"] != version
                or any(item is not None and item[-1] != 1 for item in stamp)):
            unverified_paths.append(p)
            continue
        stamps[p] = stamp
        day = boundaries(created, "day")[0]
        if day not in days and len(days) < DEFAULT_RETENTION:
            kept.append(p)
            days.add(day)
        else:
            pruned.append(p)

    if ((new is not None and (not kept or kept[0].name != new["filename"]))
            or not os.path.samestat(source_stat, source.lstat()) or not os.path.samestat(dir_stat, bdir.lstat())
            or _incomplete_operation(bdir) or _sidecars_in_dir(bdir) or candidates != _list_backup_candidates(bdir)
            or any(_artifact_stamp(p) != stamp for p, stamp in stamps.items())):
        raise BackupError("prune_blocked", 409, "Stav záloh sa zmenil; retencia zastavená.")
    if new is not None and pruned:
        _retire(bdir, pruned)

    return {
        "ok": True,
        "backup_dir": str(bdir),
        "keep": DEFAULT_RETENTION,
        "dry_run": new is None,
        "kept": [p.name for p in kept],
        "pruned": [p.name for p in pruned],
        "unverified_skipped": [p.name for p in unverified_paths],
        "kept_count": len(kept),
        "pruned_count": len(pruned),
    }


# ------------------------------------------------------------------ CLI
def _env_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise BackupError("invalid_env", 422, f"Premenná {name} nie je platné celé číslo.") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise BackupError("invalid_env", 422, f"Premenná {name} nie je platné číslo.") from exc


def _print_output(payload: dict[str, Any], *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(summary)


def _format_status_text(st: dict[str, Any]) -> str:
    lines = [
        f"BetTracker backup status: {st['status']} (ready={st['ready']}, mode_eligibility={st['mode_eligibility']})",
        f"  backup_dir: {st['backup_dir']} [{st['backup_dir_status']}]",
        f"  latest_verified_backup: {st['latest_verified_backup']}  seq={st['seq']}  "
        f"size={st['size_bytes']}  sha256={st['sha256_prefix']}  age_s={st['age_seconds']}",
        f"  verified_count: {st['total_verified_count']} / {st['total_backup_count']}  "
        f"last_verify_ok={st['last_verify_ok']}",
    ]
    for err in st["errors"]:
        lines.append(f"  ERROR: {err}")
    for rem in st["remediation"]:
        cmd_part = f" -> {rem['command']}" if rem.get("command") else ""
        lines.append(f"  REMEDIATION [{rem['code']}]: {rem['title']}{cmd_part}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m surebet.inspector.redesign.bettracker_backup",
        description="BetTracker verified backup automation, immutable restore verifier, and readiness check.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_bak = argparse.ArgumentParser(add_help=False)
    p_bak.add_argument("--db", default=os.environ.get("BETTRACKER_DB") or None,
                       help="Path to live BetTracker SQLite DB (or env BETTRACKER_DB)")
    p_bak.add_argument("--backup-dir", default=os.environ.get("BETTRACKER_BACKUPS") or None,
                       help="Path to private 0700 backup directory (or env BETTRACKER_BACKUPS)")
    p_bak.add_argument("--retention", type=int, default=None,
                       help="Retain three verified days (only 3 is accepted)")
    p_bak.add_argument("--busy-timeout", type=float, default=None,
                       help="SQLite busy timeout in seconds (default 10)")
    p_bak.add_argument("--json", action="store_true", help="Emit structured JSON output")
    sub.add_parser("predeploy", parents=[p_bak], help="Require a NEW verified predeploy snapshot")
    p_daily = sub.add_parser("backup", parents=[p_bak], help="Create a new backup (default: predeploy)")
    p_daily.add_argument("--scheduled", action="store_true",
                         help="Ensure today's daily backup; recheck a completed same-day proof without copying")

    p_ver = sub.add_parser("verify", help="Verify a specific backup file and its .sha256 manifest")
    p_ver.add_argument("backup_path", help="Path to backup .sqlite3/.sqlite file")
    p_ver.add_argument("--manifest", default=None, help="Optional explicit path to .sha256 manifest")
    p_ver.add_argument("--json", action="store_true", help="Emit structured JSON output")

    p_vl = sub.add_parser("verify-latest", help="Verify the latest backup in backup_dir")
    p_vl.add_argument("--backup-dir", default=os.environ.get("BETTRACKER_BACKUPS") or None,
                      help="Path to private 0700 backup directory (or env BETTRACKER_BACKUPS)")
    p_vl.add_argument("--json", action="store_true", help="Emit structured JSON output")

    p_st = sub.add_parser("status", help="Inspect backup readiness status (read-only)")
    p_st.add_argument("--backup-dir", default=os.environ.get("BETTRACKER_BACKUPS") or None,
                      help="Path to backup directory (or env BETTRACKER_BACKUPS)")
    p_st.add_argument("--db", default=os.environ.get("BETTRACKER_DB") or None,
                      help="Optional path to live DB (checks same-directory misconfiguration)")
    p_st.add_argument("--max-age-hours", type=float, default=None,
                      help="Maximum allowed age of latest verified backup in hours (default 36)")
    p_st.add_argument("--verify-all", action="store_true",
                      help="Run full immutable restore verification on every backup in backup_dir")
    p_st.add_argument("--strict", "--check", dest="strict", action="store_true",
                      help="Exit with code 1 if backup readiness is not healthy")
    p_st.add_argument("--json", action="store_true", help="Emit structured JSON output")

    p_pr = sub.add_parser("prune", help="Preview retention; deletion only follows a new verified backup")
    p_pr.add_argument("--db", default=os.environ.get("BETTRACKER_DB") or None,
                      help="Live source DB for the retention preview (or env BETTRACKER_DB)")
    p_pr.add_argument("--backup-dir", default=os.environ.get("BETTRACKER_BACKUPS") or None,
                      help="Path to private 0700 backup directory (or env BETTRACKER_BACKUPS)")
    p_pr.add_argument("--keep", type=int, default=None,
                      help="Number of verified days (only 3 is accepted)")
    p_pr.add_argument("--dry-run", action="store_true", help="Show what would be pruned without deleting")
    p_pr.add_argument("--json", action="store_true", help="Emit structured JSON output")

    args = ap.parse_args(argv)

    try:
        if args.cmd in ("backup", "predeploy"):
            if not args.db:
                ap.error("backup vyžaduje --db alebo premennú BETTRACKER_DB")
            if not args.backup_dir:
                ap.error("backup vyžaduje --backup-dir alebo premennú BETTRACKER_BACKUPS")
            retention = args.retention if args.retention is not None else _env_int("BETTRACKER_BACKUP_RETENTION")
            busy_timeout = (
                args.busy_timeout
                if args.busy_timeout is not None
                else _env_float("BETTRACKER_BACKUP_BUSY_TIMEOUT", DEFAULT_BUSY_TIMEOUT_S)
            )
            res = create_verified_backup(
                args.db,
                args.backup_dir,
                retention=retention,
                busy_timeout_s=busy_timeout,
                scheduled=args.cmd == "backup" and args.scheduled,
            )
            _print_output(
                res,
                as_json=args.json,
                summary=(
                    f"OK created={res['created']} backup={res['filename']} seq={res['seq']} size={res['size_bytes']} "
                    f"sha256={res['sha256_prefix']} schema=v{res['schema_version']}"
                ),
            )
            return 0

        if args.cmd == "verify":
            res = verify_backup(args.backup_path, manifest_path=args.manifest)
            summary = (
                f"OK verify={res['filename']} seq={res['seq']} size={res['size_bytes']} "
                f"sha256={res['sha256_prefix']} immutable={res['immutable_open']}"
                if res["ok"]
                else f"FAIL verify={res['filename']}: {'; '.join(res['errors'])}"
            )
            _print_output(res, as_json=args.json, summary=summary)
            return 0 if res["ok"] else 1

        if args.cmd == "verify-latest":
            if not args.backup_dir:
                ap.error("verify-latest vyžaduje --backup-dir alebo premennú BETTRACKER_BACKUPS")
            res = verify_latest_backup(args.backup_dir)
            summary = (
                f"OK verify-latest={res['filename']} seq={res['seq']} size={res['size_bytes']} "
                f"sha256={res['sha256_prefix']} immutable={res['immutable_open']}"
                if res["ok"]
                else f"FAIL verify-latest={res['filename'] or res['backup_path']}: {'; '.join(res['errors'])}"
            )
            _print_output(res, as_json=args.json, summary=summary)
            return 0 if res["ok"] else 1

        if args.cmd == "status":
            max_age = (
                args.max_age_hours
                if args.max_age_hours is not None
                else _env_float("BETTRACKER_BACKUP_MAX_AGE_HOURS", DEFAULT_MAX_AGE_HOURS)
            )
            res = inspect_backup_readiness(
                args.backup_dir,
                max_age_hours=max_age,
                db_path=args.db,
                verify_all=args.verify_all,
            )
            _print_output(res, as_json=args.json, summary=_format_status_text(res))
            if args.strict and not res["ready"]:
                return 1
            return 0

        if args.cmd == "prune":
            if not args.backup_dir:
                ap.error("prune vyžaduje --backup-dir alebo premennú BETTRACKER_BACKUPS")
            keep = args.keep
            if keep is None:
                env_keep = _env_int("BETTRACKER_BACKUP_RETENTION")
                keep = env_keep if env_keep is not None else DEFAULT_RETENTION
            res = prune_backups(args.backup_dir, db_path=args.db, keep=keep, dry_run=args.dry_run)
            _print_output(
                res,
                as_json=args.json,
                summary=(
                    f"OK prune dir={res['backup_dir']} kept={res['kept_count']} "
                    f"pruned={res['pruned_count']} dry_run={res['dry_run']}"
                ),
            )
            return 0

        ap.error(f"Neznámy príkaz: {args.cmd}")
        return 2
    except OSError:
        if args.json:
            print(json.dumps({"ok": False, "error": "backup_io_failed"}))
        else:
            print("FAIL [backup_io_failed]: Chyba súborového systému.", file=sys.stderr)
        return 1
    except BackupError as exc:
        err_payload = {
            "ok": False,
            "error": exc.code,
            "status": exc.status,
            "message": exc.message,
            **exc.extra,
        }
        if getattr(args, "json", False):
            print(json.dumps(err_payload, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(f"FAIL [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
