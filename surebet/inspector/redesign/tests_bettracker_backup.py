"""Offline tests for BetTracker verified backup automation and immutable restore verifier.

Run directly:
    python3 -m surebet.inspector.redesign.tests_bettracker_backup
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ...models import CONFIRMED
from . import bettracker_backup as bt_backup
from . import bettracker_backup_limits as limits
from . import bettracker_schema as schema
from .bettracker_store import BetStore, Ledger, _json

NOW_US = 1_750_000_000_000_000
HOUR_US = 3_600 * 1_000_000
DAY_US = 24 * HOUR_US
REPO_ROOT = Path(__file__).resolve().parents[3]
WRAPPER_SCRIPT = REPO_ROOT / "deploy" / "bin" / "surebet-bettracker-backup"
SERVICE_UNIT = REPO_ROOT / "deploy" / "systemd" / "surebet-server-bettracker-backup.service"
TIMER_UNIT = REPO_ROOT / "deploy" / "systemd" / "surebet-server-bettracker-backup.timer"
ENV_EXAMPLE = REPO_ROOT / "deploy" / "env" / "bettracker-backup.env.example"

_ROWS: dict[tuple[str, float], dict] = {}


def _resolve(key, episode, now):
    return _ROWS.get((key, episode))


def _leg(book: str, price: float, selection: str) -> dict:
    return {
        "bookmaker": book, "family": book, "book": book, "outcome": selection,
        "price": price, "event_name": "Alpha – Beta", "home": "Alpha", "away": "Beta",
        "competition": "Test League", "start_at": 1_750_000_600,
        "source": book, "trace": f"{book}|winner|{selection}",
        "updated": 1_749_999_999, "expires": 1_750_000_600,
        "fixture": f"{book}:fx1", "market_id": "winner", "selection_id": selection,
        "market_name": "Víťaz zápasu", "selection_name": selection, "url": None,
    }


def _bet_payload(key: str = "opp-bak-1", episode: float = 100.0, req_id: str = "req-bak-1") -> dict:
    legs = [_leg("fortuna", 2.1, "home"), _leg("tipsport", 2.0, "away")]
    row = {
        "key": key, "first_seen": episode, "market": "Víťaz zápasu", "canonical_market": "h2h",
        "live": False, "profit": 1.0, "expires_at": 1_750_000_030, "identity_verified": True,
        "settlement": "verified", "klass": CONFIRMED, "sport": "tennis", "league": "Test League",
        "home": "Alpha", "away": "Beta", "start": "2025-06-15T15:16:40+00:00", "legs": legs,
    }
    _ROWS[(key, episode)] = row
    return {
        "client_request_id": req_id, "allow_overdraw": False,
        "stakes_eur": [20.0, 21.0], "calc": None,
        "opportunity": {
            "key": key, "episode": episode, "market": row["market"],
            "label": "Alpha – Beta", "sport": "tennis", "league": "Test League",
            "home": "Alpha", "away": "Beta", "start": 1_750_000_600,
            "first_seen": 1_750_000_000, "profit_pct": 1.0,
            "identity_verified": True, "settlement_status": "compatible",
            "legs": copy.deepcopy(legs), "raw": copy.deepcopy(row),
        },
    }


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_v1_betstore(db_path: Path) -> tuple[BetStore, int]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(db_path.parent, 0o700)
    clock = [1_750_000_000.0]
    store = BetStore(db_path, now=lambda: clock[0], resolve=_resolve)
    store.set_available("fortuna", 250.0, "opening")
    store.set_available("tipsport", 250.0, "opening")
    bet, created = store.add_bet(_bet_payload())
    assert created and bet["status"] == "pending"
    os.chmod(db_path, 0o600)
    # 2 manual balance entries + 2 reserve entries = 4 ledger_log rows
    return store, 4


def _make_v2_ledger(v1_path: Path, v2_path: Path) -> int:
    v2_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(v2_path.parent, 0o700)
    schema.migrate(v1_path, v2_path, now=NOW_US)
    conn = sqlite3.connect(f"file:{v2_path}?mode=ro", uri=True)
    try:
        seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
    finally:
        conn.close()
    assert seq > 0
    return seq


def _expect_backup_error(fn, expected_code: str | None = None):
    try:
        fn()
    except bt_backup.BackupError as exc:
        if expected_code is not None:
            assert exc.code == expected_code, (expected_code, exc.code, exc.message)
        return exc
    raise AssertionError(f"Expected BackupError({expected_code!r})")


def _test_v1_betstore_backup_and_verify(root: Path) -> None:
    db_dir = root / "v1_db"
    bak_dir = root / "v1_backups"
    db_path = db_dir / "tracker.sqlite3"
    _, expected_seq = _make_v1_betstore(db_path)
    src_sha_before = _sha(db_path)

    res = bt_backup.create_verified_backup(db_path, bak_dir, now_us=NOW_US)
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["schema_version"] == 1
    assert res["seq"] == expected_seq and res["last_seq"] == expected_seq
    assert res["journal_mode"] == "delete"

    bak_path = Path(res["backup_path"])
    manifest_path = Path(res["manifest_path"])
    meta_path = Path(res["meta_path"])
    assert bak_path.exists() and manifest_path.exists() and meta_path.exists()
    assert stat.S_IMODE(bak_dir.lstat().st_mode) == 0o700
    assert stat.S_IMODE(bak_path.lstat().st_mode) == 0o600
    assert stat.S_IMODE(manifest_path.lstat().st_mode) == 0o600
    assert stat.S_IMODE(meta_path.lstat().st_mode) == 0o600

    # Zero sidecars left beside backup or inside backup_dir
    assert not any(
        p.name.endswith(("-wal", "-shm", "-journal")) for p in bak_dir.iterdir()
    )
    # Source DB untouched
    assert _sha(db_path) == src_sha_before

    # Verify manifest fields
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["sha256"] == _sha(bak_path) == res["sha256"]
    assert manifest["size"] == bak_path.stat().st_size == res["size_bytes"]
    assert manifest["last_seq"] == expected_seq and manifest["seq"] == expected_seq
    assert manifest["user_version"] == 1 and manifest["application_id"] == bt_backup.APP_ID

    # Verify structured meta.json
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["verified"] is True
    assert meta["sha256"] == res["sha256"]
    assert meta["seq"] == expected_seq
    assert meta["verify_result"]["ok"] is True
    assert meta["verify_result"]["immutable_open"] is True

    # Standalone verify_backup passes
    vr = bt_backup.verify_backup(bak_path, now_us=NOW_US + 5_000_000)
    assert vr["ok"] is True, vr
    assert vr["immutable_open"] is True
    assert vr["seq"] == expected_seq
    assert vr["size_bytes"] == bak_path.stat().st_size
    assert vr["sha256"] == res["sha256"]
    assert vr["sha256_prefix"] == res["sha256"][:12]
    assert vr["sidecars_found"] == []
    assert vr["errors"] == [] and vr["error_codes"] == []
    assert all(vr["checks"].values()), vr["checks"]

    # Demo BetStore DB must be rejected
    demo_path = root / "demo_dir" / "demo.sqlite3"
    demo_path.parent.mkdir(mode=0o700)
    BetStore(demo_path, demo=True)
    _expect_backup_error(
        lambda: bt_backup.create_verified_backup(demo_path, root / "demo_baks", now_us=NOW_US),
        "demo_db_rejected",
    )

    # Same directory as live DB must be rejected
    _expect_backup_error(
        lambda: bt_backup.create_verified_backup(db_path, db_dir, now_us=NOW_US),
        "same_as_db_dir",
    )


def _test_v2_live_wal_and_schema_compat(root: Path) -> None:
    v1_path = root / "v2_src" / "v1.sqlite3"
    v2_path = root / "v2_live" / "ledger.sqlite3"
    bak_dir = root / "v2_backups"
    _make_v1_betstore(v1_path)
    base_seq = _make_v2_ledger(v1_path, v2_path)

    # Open live v2 Ledger (WAL mode) and write a committed transaction left in -wal (autocheckpoint=0)
    ledger = Ledger(v2_path, now=lambda: NOW_US + 1_000_000)
    try:
        with ledger.locked(write=True) as db:
            db.execute("PRAGMA wal_autocheckpoint = 0")
            db.execute("UPDATE control SET version = version + 1 WHERE id = 1")
        wal_file = Path(str(v2_path) + "-wal")
        assert wal_file.exists() and wal_file.stat().st_size > 0

        # Online backup MUST capture live WAL state without touching writer and emit zero sidecars
        res = bt_backup.create_verified_backup(v2_path, bak_dir, now_us=NOW_US + 2_000_000)
        assert res["ok"] is True
        assert res["schema_version"] == 2
        assert res["seq"] == base_seq
        bak_path = Path(res["backup_path"])
        # Header bytes 18..20 must be DELETE journal format (0x01, 0x01), not WAL (0x02, 0x02)
        assert bak_path.read_bytes()[18:20] == b"\x01\x01"
        assert not any(
            p.name.endswith(("-wal", "-shm", "-journal")) for p in bak_dir.iterdir()
        )
        vr = bt_backup.verify_backup(bak_path, now_us=NOW_US + 3_000_000)
        assert vr["ok"] is True, vr
        assert vr["control"]["version"] == 1  # captured uncheckpointed WAL update!
        assert vr["immutable_open"] is True
    finally:
        ledger.close()

    # Bidirectional compatibility with bettracker_schema.restore()
    restored_dir = root / "v2_restored"
    restored_dir.mkdir(mode=0o700)
    restored_path = restored_dir / "restored.sqlite3"
    rrep = schema.restore(bak_path, restored_path, now=NOW_US + 10_000_000)
    assert rrep["sha256"] == res["sha256"]
    assert rrep["backup_last_seq"] == base_seq
    assert rrep["last_seq"] == base_seq + 1
    assert rrep["restore_pending"] is True and rrep["stopped"] is True

    # Compatibility in reverse: verify a backup created directly by bettracker_schema.backup()
    schema_bak_dir = root / "schema_baks"
    schema_bak = schema_bak_dir / "bettracker-legacy-schema.sqlite"
    srep = schema.backup(v2_path, schema_bak)
    assert schema_bak.read_bytes()[18:20] == b"\x01\x01"
    # Ordinary read-only SQLite tools must not leave WAL/SHM beside new snapshots.
    probe = sqlite3.connect(schema_bak.as_uri() + "?mode=ro", uri=True)
    try:
        assert probe.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        probe.close()
    vr2 = bt_backup.verify_backup(schema_bak, now_us=NOW_US + 12_000_000)
    assert vr2["ok"] is True, vr2
    assert vr2["sha256"] == srep["sha256"]
    assert vr2["seq"] == srep["last_seq"]

    # Older standalone snapshots retained WAL headers. Even their verification
    # and offline restore must leave the entire input directory untouched.
    probe = sqlite3.connect(schema_bak)
    try:
        assert probe.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        probe.close()
    srep["sha256"] = _sha(schema_bak)
    bt_backup.manifest_path_for(schema_bak).write_text(_json(srep), encoding="utf-8")
    assert schema_bak.read_bytes()[18:20] == b"\x02\x02"
    before = {p.name: _sha(p) for p in schema_bak_dir.iterdir()}
    assert len(before) == 2
    assert bt_backup.verify_latest_backup(schema_bak_dir)["ok"]
    assert bt_backup.inspect_backup_readiness(schema_bak_dir, verify_all=True)["ready"]
    schema.restore(schema_bak, restored_dir / "legacy.sqlite3")
    assert {p.name: _sha(p) for p in schema_bak_dir.iterdir()} == before

    # A zero-byte WAL is still untrusted. Do not ignore or remove historical pairs.
    os.utime(schema_bak, ns=(NOW_US * 1000, NOW_US * 1000))
    newer = bt_backup.create_verified_backup(v2_path, schema_bak_dir, now_us=NOW_US + 2 * HOUR_US)
    Path(str(schema_bak) + "-wal").touch(mode=0o600)
    Path(str(schema_bak) + "-shm").write_bytes(bytes(32768))
    before = {p.name: _sha(p) for p in schema_bak_dir.iterdir()}
    assert bt_backup.verify_backup(newer["backup_path"])["ok"]
    assert "orphan_sidecar_present" in bt_backup.verify_latest_backup(schema_bak_dir)["error_codes"]
    assert not bt_backup.inspect_backup_readiness(schema_bak_dir, verify_all=True)["ready"]
    assert {p.name: _sha(p) for p in schema_bak_dir.iterdir()} == before

    # v2 adversarial checks (even when attacker forges matching .sha256 manifest):
    adv_dir = root / "v2_adv"
    adv_dir.mkdir(mode=0o700)

    def forge_v2(name: str, mutate_sql: list[str], *, seq_override: int | None = None) -> Path:
        fp = adv_dir / f"{name}.sqlite3"
        fp.write_bytes(bak_path.read_bytes())
        fp.chmod(0o600)
        c = sqlite3.connect(str(fp))
        try:
            for sql in mutate_sql:
                c.execute(sql)
            c.commit()
            cur_seq = int(c.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
        finally:
            c.close()
        m = {
            "application_id": bt_backup.APP_ID,
            "user_version": 2,
            "schema_version": 2,
            "last_seq": cur_seq if seq_override is None else seq_override,
            "seq": cur_seq if seq_override is None else seq_override,
            "sha256": _sha(fp),
            "size": fp.stat().st_size,
            "size_bytes": fp.stat().st_size,
        }
        bt_backup.manifest_path_for(fp).write_text(_json(m), encoding="utf-8")
        return fp

    # 1) Dropped insert-only trigger -> MUST FAIL schema_missing_triggers
    no_trig = forge_v2("v2_no_trigger", ["DROP TRIGGER events_no_delete"])
    vr_nt = bt_backup.verify_backup(no_trig, now_us=NOW_US)
    assert vr_nt["ok"] is False and "schema_missing_triggers" in vr_nt["error_codes"], vr_nt

    # 2) Corrupted hold conservation (holds.amount != SUM(entries.held)) -> MUST FAIL ledger_continuity_failed
    bad_hold = forge_v2("v2_bad_hold", ["UPDATE holds SET amount = amount + 1"])
    vr_bh = bt_backup.verify_backup(bad_hold, now_us=NOW_US)
    assert vr_bh["ok"] is False and "ledger_continuity_failed" in vr_bh["error_codes"], vr_bh

    # 3) Gap in events.seq (delete seq=1 after dropping trigger + recreating it) -> MUST FAIL journal_continuity_failed
    gap_v2 = forge_v2(
        "v2_seq_gap",
        [
            "PRAGMA foreign_keys = OFF",
            "DROP TRIGGER events_no_delete",
            "DROP TRIGGER entries_no_delete",
            "DELETE FROM entries WHERE seq = 1",
            "DELETE FROM events WHERE seq = 1",
            "CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events je insert-only'); END",
            "CREATE TRIGGER entries_no_delete BEFORE DELETE ON entries BEGIN SELECT RAISE(ABORT, 'entries je insert-only'); END",
        ],
    )
    vr_gap = bt_backup.verify_backup(gap_v2, now_us=NOW_US)
    assert vr_gap["ok"] is False and "journal_continuity_failed" in vr_gap["error_codes"], vr_gap

    # Each retained point must survive full verification and represent a different day.
    ret_dir = root / "v2_retention"
    r1, r2, r3, r4 = [
        bt_backup.create_verified_backup(v2_path, ret_dir, retention=3, now_us=NOW_US + i * DAY_US)
        for i in (1, 2, 3, 5)
    ]
    assert r4["pruned"]["kept_count"] == 3 and r4["pruned"]["pruned_count"] == 1
    for key in ("backup_path", "manifest_path", "meta_path"):
        assert not Path(r1[key]).exists()
        assert all(Path(r[key]).exists() for r in (r2, r3, r4))


def _test_tampering_sidecars_and_corruption(root: Path) -> None:
    db_path = root / "tamper_src" / "tracker.sqlite3"
    bak_dir = root / "tamper_baks"
    _make_v1_betstore(db_path)
    res = bt_backup.create_verified_backup(db_path, bak_dir, now_us=NOW_US)
    orig_bak = Path(res["backup_path"])
    orig_manifest = Path(res["manifest_path"])
    orig_bytes = orig_bak.read_bytes()
    orig_manifest_data = json.loads(orig_manifest.read_text(encoding="utf-8"))

    work = root / "tamper_work"
    work.mkdir(mode=0o700)

    def copy_valid(name: str) -> tuple[Path, Path]:
        bp = work / f"{name}.sqlite3"
        mp = bt_backup.manifest_path_for(bp)
        bp.write_bytes(orig_bytes)
        bp.chmod(0o600)
        mp.write_text(_json(orig_manifest_data), encoding="utf-8")
        mp.chmod(0o600)
        return bp, mp

    # 1. Tampered backup DB bytes -> MUST FAIL
    bp, _ = copy_valid("tampered_bytes")
    mut = bytearray(bp.read_bytes())
    mut[len(mut) // 2] ^= 0xFF
    bp.write_bytes(bytes(mut))
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False
    assert "sha256_mismatch" in vr["error_codes"], vr
    assert vr["checks"]["sha256"] is False

    # 2. Missing .sha256 manifest -> MUST FAIL
    bp, mp = copy_valid("missing_manifest")
    mp.unlink()
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False
    assert "manifest_missing" in vr["error_codes"], vr

    # 3. Tampered .sha256 manifest (corrupt JSON, wrong sha256, wrong size, wrong seq, bool-as-int, demo app_id)
    bp, mp = copy_valid("corrupt_manifest")
    mp.write_text("{not-json", encoding="utf-8")
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "manifest_invalid" in vr["error_codes"], vr

    bp, mp = copy_valid("wrong_sha_manifest")
    bad_m = dict(orig_manifest_data, sha256="0" * 64)
    mp.write_text(_json(bad_m), encoding="utf-8")
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "sha256_mismatch" in vr["error_codes"], vr

    bp, mp = copy_valid("wrong_size_manifest")
    bad_m = dict(orig_manifest_data, size=orig_manifest_data["size"] + 1, size_bytes=orig_manifest_data["size"] + 1)
    mp.write_text(_json(bad_m), encoding="utf-8")
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "size_mismatch" in vr["error_codes"], vr

    bp, mp = copy_valid("wrong_seq_manifest")
    bad_m = dict(orig_manifest_data, last_seq=orig_manifest_data["last_seq"] + 99, seq=orig_manifest_data["last_seq"] + 99)
    mp.write_text(_json(bad_m), encoding="utf-8")
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "seq_mismatch" in vr["error_codes"], vr

    bp, mp = copy_valid("bool_int_manifest")
    bad_m = dict(orig_manifest_data, last_seq=True, seq=True)
    mp.write_text(_json(bad_m), encoding="utf-8")
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "manifest_invalid_seq" in vr["error_codes"], vr

    bp, mp = copy_valid("demo_app_manifest")
    bad_m = dict(orig_manifest_data, application_id=bt_backup.DEMO_APP_ID)
    mp.write_text(_json(bad_m), encoding="utf-8")
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "manifest_invalid_app_id" in vr["error_codes"], vr

    # 4. Sidecar -wal / -shm / -journal files next to valid backup -> MUST FAIL (87b0bac zero bypass)
    bp, _ = copy_valid("sidecar_wal_real")
    # Build a real uncheckpointed -wal altering balances while main DB file & sha256 stay 100% valid
    stage = work / "stage_wal.sqlite3"
    stage.write_bytes(orig_bytes)
    sconn = sqlite3.connect(str(stage))
    try:
        sconn.execute("PRAGMA journal_mode = WAL")
        sconn.execute("PRAGMA wal_autocheckpoint = 0")
        sconn.execute("UPDATE balances SET balance_cents = 99999999 WHERE book = 'fortuna'")
        sconn.commit()
        stage_wal = Path(str(stage) + "-wal")
        assert stage_wal.exists() and stage_wal.stat().st_size > 0
        Path(str(bp) + "-wal").write_bytes(stage_wal.read_bytes())
        stage_shm = Path(str(stage) + "-shm")
        if stage_shm.exists():
            Path(str(bp) + "-shm").write_bytes(stage_shm.read_bytes())
    finally:
        sconn.close()
    assert _sha(bp) == orig_manifest_data["sha256"]
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False
    assert "sidecar_present" in vr["error_codes"], vr
    assert vr["checks"]["no_sidecars"] is False
    assert vr["immutable_open"] is False
    assert any(s.endswith("-wal") for s in vr["sidecars_found"])

    for suf in ("-wal", "-shm", "-journal"):
        bp, _ = copy_valid(f"sidecar_single_{suf.strip('-')}")
        side = Path(str(bp) + suf)
        side.write_bytes(b"unverified-sidecar")
        vr = bt_backup.verify_backup(bp, now_us=NOW_US)
        assert vr["ok"] is False and "sidecar_present" in vr["error_codes"], (suf, vr)
        assert side.name in vr["sidecars_found"]

    # Broken symlink -wal next to backup -> MUST FAIL
    bp, _ = copy_valid("sidecar_symlink_wal")
    Path(str(bp) + "-wal").symlink_to(work / "nonexistent-wal")
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "sidecar_present" in vr["error_codes"], vr

    # Symlink backup file or symlink manifest -> MUST FAIL
    sym_bak = work / "symlink_bak.sqlite3"
    sym_bak.symlink_to(orig_bak)
    vr = bt_backup.verify_backup(sym_bak, now_us=NOW_US)
    assert vr["ok"] is False and "symlink_rejected" in vr["error_codes"], vr

    bp, mp = copy_valid("symlink_manifest")
    mp.unlink()
    mp.symlink_to(orig_manifest)
    vr = bt_backup.verify_backup(bp, now_us=NOW_US)
    assert vr["ok"] is False and "manifest_symlink_rejected" in vr["error_codes"], vr

    # 5. Truncated / corrupt / fake SQLite file EVEN WITH matching forged manifest -> MUST FAIL
    trunc_bp = work / "truncated.sqlite3"
    trunc_bp.write_bytes(orig_bytes[:512])
    trunc_bp.chmod(0o600)
    trunc_m = dict(orig_manifest_data, sha256=_sha(trunc_bp), size=512, size_bytes=512)
    bt_backup.manifest_path_for(trunc_bp).write_text(_json(trunc_m), encoding="utf-8")
    vr = bt_backup.verify_backup(trunc_bp, now_us=NOW_US)
    assert vr["ok"] is False
    assert "sqlite_integrity_failed" in vr["error_codes"], vr

    garbage_bp = work / "garbage.sqlite3"
    garbage_bp.write_bytes(b"NOT A SQLITE DATABASE" * 100)
    garbage_bp.chmod(0o600)
    garbage_m = dict(orig_manifest_data, sha256=_sha(garbage_bp), size=garbage_bp.stat().st_size, size_bytes=garbage_bp.stat().st_size)
    bt_backup.manifest_path_for(garbage_bp).write_text(_json(garbage_m), encoding="utf-8")
    vr = bt_backup.verify_backup(garbage_bp, now_us=NOW_US)
    assert vr["ok"] is False
    assert "invalid_sqlite_header" in vr["error_codes"], vr

    empty_bp = work / "empty.sqlite3"
    empty_bp.write_bytes(b"")
    empty_bp.chmod(0o600)
    vr = bt_backup.verify_backup(empty_bp, now_us=NOW_US)
    assert vr["ok"] is False and "backup_empty" in vr["error_codes"], vr

    # Valid SQLite file with BetTracker APP_ID & user_version=2 but missing BetTracker tables -> MUST FAIL
    fake_bp = work / "fake_schema.sqlite3"
    fc = sqlite3.connect(str(fake_bp))
    try:
        fc.execute(f"PRAGMA application_id = {bt_backup.APP_ID}")
        fc.execute("PRAGMA user_version = 2")
        fc.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
        fc.commit()
    finally:
        fc.close()
    fake_bp.chmod(0o600)
    fake_m = {
        "application_id": bt_backup.APP_ID, "user_version": 2, "schema_version": 2,
        "last_seq": 0, "seq": 0, "sha256": _sha(fake_bp),
        "size": fake_bp.stat().st_size, "size_bytes": fake_bp.stat().st_size,
    }
    bt_backup.manifest_path_for(fake_bp).write_text(_json(fake_m), encoding="utf-8")
    vr = bt_backup.verify_backup(fake_bp, now_us=NOW_US)
    assert vr["ok"] is False and "schema_missing_tables" in vr["error_codes"], vr

    # Tampered accounting parity (balance modified in SQLite + forged sha256) -> MUST FAIL ledger_continuity
    bad_ledger_bp = work / "bad_accounting.sqlite3"
    bad_ledger_bp.write_bytes(orig_bytes)
    bad_ledger_bp.chmod(0o600)
    bc = sqlite3.connect(str(bad_ledger_bp))
    try:
        bc.execute("UPDATE balances SET balance_cents = balance_cents + 500 WHERE book = 'fortuna'")
        bc.commit()
    finally:
        bc.close()
    bl_m = dict(
        orig_manifest_data,
        sha256=_sha(bad_ledger_bp),
        size=bad_ledger_bp.stat().st_size,
        size_bytes=bad_ledger_bp.stat().st_size,
    )
    bt_backup.manifest_path_for(bad_ledger_bp).write_text(_json(bl_m), encoding="utf-8")
    vr = bt_backup.verify_backup(bad_ledger_bp, now_us=NOW_US)
    assert vr["ok"] is False and "ledger_continuity_failed" in vr["error_codes"], vr


def _test_private_permissions_and_ownership(root: Path) -> None:
    db_path = root / "perm_src" / "tracker.sqlite3"
    bak_dir = root / "perm_baks"
    _make_v1_betstore(db_path)
    bak = Path(bt_backup.create_verified_backup(db_path, bak_dir, now_us=NOW_US)["backup_path"])

    def verify():
        return bt_backup.verify_backup(bak, now_us=NOW_US)

    def latest():
        return bt_backup.verify_latest_backup(bak_dir, now_us=NOW_US)

    def cli_latest_rc() -> int:
        return subprocess.run(
            [sys.executable, "-m", "surebet.inspector.redesign.bettracker_backup",
             "verify-latest", "--backup-dir", str(bak_dir), "--json"],
            cwd=REPO_ROOT, capture_output=True, text=True,
        ).returncode

    def assert_dir_rejected() -> None:
        res = latest()
        assert res["ok"] is False and res["error_codes"] == ["insecure_permissions"], res
        assert not any(res["checks"].values()), res["checks"]
        st = bt_backup.inspect_backup_readiness(bak_dir, now_us=NOW_US)
        assert st["ready"] is False and st["backup_dir_status"] == "insecure_permissions", st

    def assert_file_rejected() -> None:
        for res in (verify(), latest()):
            assert res["ok"] is False and res["error_codes"] == ["backup_insecure_permissions"], res
            assert res["checks"]["path"] is False and res["sha256"] is None
        st = bt_backup.inspect_backup_readiness(bak_dir, now_us=NOW_US)
        assert st["ready"] is False and st["total_verified_count"] == 0, st
        assert bt_backup._lightweight_verified_check(bak) is False

    assert verify()["ok"] is True and latest()["ok"] is True and cli_latest_rc() == 0

    for mode in (0o755, 0o750, 0o701, 0o500):
        os.chmod(bak_dir, mode)
        assert_dir_rejected()
    os.chmod(bak_dir, 0o755)
    assert cli_latest_rc() == 1
    os.chmod(bak_dir, 0o700)

    for mode in (0o644, 0o640, 0o620, 0o604, 0o601):
        os.chmod(bak, mode)
        assert_file_rejected()
    assert cli_latest_rc() == 1
    os.chmod(bak, 0o600)

    # Cudzí vlastník: bez roota sa simuluje posunom euid, súbor a adresár zvlášť.
    with patch.object(bt_backup.os, "geteuid", return_value=os.geteuid() + 1):
        assert_dir_rejected()
        res = verify()
        assert res["ok"] is False and res["error_codes"] == ["backup_insecure_permissions"], res
        with patch.object(bt_backup, "_is_private_dir", return_value=True):
            assert_file_rejected()

    assert verify()["ok"] is True and latest()["ok"] is True


def _test_inspect_backup_readiness(root: Path) -> None:
    # 1. Unconfigured (None)
    st = bt_backup.inspect_backup_readiness(None, now_us=NOW_US)
    assert st["status"] == "unconfigured" and st["ready"] is False
    assert st["configured"] is False and st["backup_dir_ok"] is False
    assert st["mode"] == "MANUAL" and st["mode_eligibility"] == "manual_facts_only"
    assert st["exposure_unlocked"] is False and st["automated_betting"] is False
    assert st["remediation"]

    # 2. Missing dir
    missing = root / "does_not_exist"
    st = bt_backup.inspect_backup_readiness(missing, now_us=NOW_US)
    assert st["status"] == "missing_dir" and st["backup_dir_status"] == "missing"
    assert st["ready"] is False and st["total_verified_count"] == 0
    assert st["remediation"]

    # 3. Insecure permissions (0755)
    loose = root / "loose_dir"
    loose.mkdir(mode=0o755)
    os.chmod(loose, 0o755)
    st = bt_backup.inspect_backup_readiness(loose, now_us=NOW_US)
    assert st["status"] == "insecure_dir" and st["backup_dir_status"] == "insecure_permissions"
    assert st["ready"] is False and st["remediation"]

    # 4. Symlink dir
    real_dir = root / "real_empty_dir"
    real_dir.mkdir(mode=0o700)
    sym_dir = root / "sym_dir"
    sym_dir.symlink_to(real_dir)
    st = bt_backup.inspect_backup_readiness(sym_dir, now_us=NOW_US)
    assert st["status"] == "insecure_dir" and st["backup_dir_status"] == "symlink"
    assert st["ready"] is False

    # 5. Same dir as live DB
    db_dir = root / "ready_db"
    db_path = db_dir / "tracker.sqlite3"
    _, expected_seq = _make_v1_betstore(db_path)
    st = bt_backup.inspect_backup_readiness(db_dir, db_path=db_path, now_us=NOW_US)
    assert st["status"] == "insecure_dir" and st["backup_dir_status"] == "same_as_db_dir"
    assert st["ready"] is False

    # 6. Empty dir (valid 0700)
    empty_dir = root / "empty_baks"
    empty_dir.mkdir(mode=0o700)
    st = bt_backup.inspect_backup_readiness(empty_dir, now_us=NOW_US)
    assert st["status"] == "empty" and st["backup_dir_status"] == "ok" and st["backup_dir_ok"] is True
    assert st["ready"] is False and st["total_backup_count"] == 0 and st["total_verified_count"] == 0
    assert st["mode_eligibility"] == "manual_facts_only"
    assert st["remediation"]

    # 7. Healthy verified backup
    bak1 = bt_backup.create_verified_backup(db_path, empty_dir, now_us=NOW_US)
    st = bt_backup.inspect_backup_readiness(empty_dir, max_age_hours=36, now_us=NOW_US + 2 * HOUR_US)
    assert st["status"] == "healthy" and st["ready"] is True and st["verified"] is True
    assert st["mode"] == "MANUAL" and st["mode_eligibility"] == "manual_backup_verified"
    assert st["exposure_unlocked"] is True and st["automated_betting"] is False
    assert st["backup_dir_status"] == "ok"
    assert st["latest_verified_backup"] == bak1["filename"]
    assert st["timestamp"] == bak1["timestamp"]
    assert st["age_seconds"] == 2 * 3600
    assert st["seq"] == expected_seq and st["last_seq"] == expected_seq
    assert st["size_bytes"] == bak1["size_bytes"]
    assert st["sha256_prefix"] == bak1["sha256"][:12]
    assert st["last_verify_ok"] is True and st["verify_status"] == "ok"
    assert st["last_verify_errors"] == [] and st["errors"] == []
    assert st["total_verified_count"] == 1 and st["verified_count"] == 1
    assert st["remediation"] == []

    # 8. Stale backup (40 hours old > 36h max_age_hours)
    st_stale = bt_backup.inspect_backup_readiness(empty_dir, max_age_hours=36, now_us=NOW_US + 40 * HOUR_US)
    assert st_stale["status"] == "stale" and st_stale["ready"] is False
    assert st_stale["verify_status"] == "stale"
    assert st_stale["mode_eligibility"] == "manual_facts_only"
    assert st_stale["exposure_unlocked"] is False
    assert st_stale["latest_verified_backup"] == bak1["filename"]
    assert st_stale["age_seconds"] == 40 * 3600
    assert st_stale["seq"] == expected_seq
    assert st_stale["total_verified_count"] == 1
    assert "backup_stale" in st_stale["error_codes"]
    assert st_stale["remediation"]

    # 9. Failed latest backup (newer backup in dir has rogue -wal sidecar; older verified backup remains visible)
    bak2 = bt_backup.create_verified_backup(db_path, empty_dir, now_us=NOW_US + DAY_US)
    rogue_wal = Path(bak2["backup_path"] + "-wal")
    rogue_wal.write_bytes(b"rogue-wal")
    st_fail = bt_backup.inspect_backup_readiness(empty_dir, max_age_hours=36, now_us=NOW_US + DAY_US)
    assert st_fail["status"] == "failed" and st_fail["ready"] is False
    assert st_fail["verify_status"] == "failed"
    assert st_fail["last_verify_ok"] is False
    assert st_fail["mode_eligibility"] == "manual_facts_only"
    assert st_fail["latest_backup"] == bak2["filename"]
    assert st_fail["latest_verified_backup"] == bak1["filename"]
    assert st_fail["total_backup_count"] == 2
    assert st_fail["total_verified_count"] == 1
    assert "sidecar_present" in st_fail["error_codes"]
    assert st_fail["last_verify_errors"] and st_fail["remediation"]
    rogue_wal.unlink()

    # 10. Tampered .meta.json marked verified=False -> detected as failed in BOTH readiness & verify_latest_backup
    meta2 = Path(bak2["meta_path"])
    orig_meta2_text = meta2.read_text(encoding="utf-8")
    mdata = json.loads(orig_meta2_text)
    mdata["verified"] = False
    meta2.write_text(_json(mdata), encoding="utf-8")
    st_meta = bt_backup.inspect_backup_readiness(empty_dir, max_age_hours=36, now_us=NOW_US + DAY_US)
    assert st_meta["status"] == "failed" and st_meta["ready"] is False
    assert "meta_marked_failed" in st_meta["error_codes"]
    vl_meta = bt_backup.verify_latest_backup(empty_dir, now_us=NOW_US + 4 * HOUR_US)
    assert vl_meta["ok"] is False and "meta_marked_failed" in vl_meta["error_codes"], vl_meta

    # Mismatched sha256 in .meta.json -> verify_latest_backup MUST fail closed
    mdata_sha = json.loads(orig_meta2_text)
    mdata_sha["sha256"] = "0" * 64
    meta2.write_text(_json(mdata_sha), encoding="utf-8")
    vl_sha = bt_backup.verify_latest_backup(empty_dir, now_us=NOW_US + 4 * HOUR_US)
    assert vl_sha["ok"] is False and "meta_mismatch" in vl_sha["error_codes"], vl_sha

    # Symlinked .meta.json -> verify_latest_backup MUST fail closed
    meta2.unlink()
    meta2.symlink_to(Path(bak1["meta_path"]))
    vl_sym = bt_backup.verify_latest_backup(empty_dir, now_us=NOW_US + 4 * HOUR_US)
    assert vl_sym["ok"] is False and "meta_invalid" in vl_sym["error_codes"], vl_sym
    meta2.unlink()
    meta2.write_text(orig_meta2_text, encoding="utf-8")
    meta2.chmod(0o600)

    # 11. Orphan SQLite sidecar in backup_dir -> BOTH readiness & verify_latest_backup MUST fail closed
    orphan_wal = empty_dir / "rogue.sqlite3-wal"
    orphan_wal.write_bytes(b"orphan-wal")
    st_orphan = bt_backup.inspect_backup_readiness(empty_dir, max_age_hours=36, now_us=NOW_US + 4 * HOUR_US)
    assert st_orphan["status"] == "failed" and st_orphan["ready"] is False
    assert "orphan_sidecar_present" in st_orphan["error_codes"], st_orphan
    vl_orphan = bt_backup.verify_latest_backup(empty_dir, now_us=NOW_US + 4 * HOUR_US)
    assert vl_orphan["ok"] is False
    assert "orphan_sidecar_present" in vl_orphan["error_codes"], vl_orphan
    assert vl_orphan["checks"]["no_sidecars"] is False
    assert "rogue.sqlite3-wal" in vl_orphan["sidecars_found"]
    orphan_wal.unlink()

    # After cleanup, verify_latest_backup & readiness return clean healthy
    assert bt_backup.verify_latest_backup(empty_dir, now_us=NOW_US + DAY_US)["ok"] is True
    assert bt_backup.inspect_backup_readiness(empty_dir, max_age_hours=36, now_us=NOW_US + DAY_US)["ready"] is True

    # 12. Linux symlink allowlist: when _DARWIN_SYSTEM_SYMLINKS is empty, /tmp MUST NOT be allowlisted
    saved_darwin = bt_backup._DARWIN_SYSTEM_SYMLINKS
    try:
        bt_backup._DARWIN_SYSTEM_SYMLINKS = {}
        assert bt_backup._is_allowed_system_symlink(Path("/tmp")) is False
        assert bt_backup._is_allowed_system_symlink(Path("/var")) is False
    finally:
        bt_backup._DARWIN_SYSTEM_SYMLINKS = saved_darwin


def _run_cli(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "surebet.inspector.redesign.bettracker_backup", *args],
        env=env,
        capture_output=True,
        text=True,
    )


def _test_cli_and_prune_and_wrapper(root: Path) -> None:
    db_path = root / "cli_db" / "tracker.sqlite3"
    bak_dir = root / "cli_backups"
    _make_v1_betstore(db_path)

    # Create 4 verified backups spaced in time via library + CLI
    b1 = bt_backup.create_verified_backup(db_path, bak_dir, now_us=NOW_US)
    b2 = bt_backup.create_verified_backup(db_path, bak_dir, now_us=NOW_US + DAY_US)
    b3 = bt_backup.create_verified_backup(db_path, bak_dir, now_us=NOW_US + 2 * DAY_US)

    # CLI backup
    r = _run_cli("backup", "--db", str(db_path), "--backup-dir", str(bak_dir), "--json")
    assert r.returncode == 0, r.stderr
    b4 = json.loads(r.stdout)
    assert b4["ok"] is True and b4["verified"] is True

    # CLI verify (pass)
    r = _run_cli("verify", b4["backup_path"], "--json")
    assert r.returncode == 0, r.stderr
    v4 = json.loads(r.stdout)
    assert v4["ok"] is True and v4["immutable_open"] is True

    # CLI verify-latest (pass)
    r = _run_cli("verify-latest", "--backup-dir", str(bak_dir), "--json")
    assert r.returncode == 0, r.stderr
    vl = json.loads(r.stdout)
    assert vl["ok"] is True and vl["filename"] == b4["filename"]

    # CLI status --json
    r = _run_cli("status", "--backup-dir", str(bak_dir), "--json")
    assert r.returncode == 0, r.stderr
    st = json.loads(r.stdout)
    assert st["status"] == "healthy" and st["ready"] is True and st["total_verified_count"] == 3
    assert not Path(b1["backup_path"]).exists()

    # CLI status --strict on empty dir exits 1
    empty_cli_dir = root / "cli_empty"
    empty_cli_dir.mkdir(mode=0o700)
    r_empty = _run_cli("status", "--backup-dir", str(empty_cli_dir), "--json", "--strict")
    assert r_empty.returncode == 1
    assert json.loads(r_empty.stdout)["status"] == "empty"

    # Drop an unverified forensic artifact; prune must NOT delete unverified artifacts
    unverified_file = bak_dir / "corrupt-evidence.sqlite3"
    unverified_file.write_bytes(b"corrupt")
    unverified_file.chmod(0o600)

    # CLI prune --dry-run
    r_dry = _run_cli("prune", "--db", str(db_path), "--backup-dir", str(bak_dir), "--dry-run", "--json")
    assert r_dry.returncode == 0, r_dry.stderr
    dry = json.loads(r_dry.stdout)
    assert dry["dry_run"] is True and dry["kept_count"] == 3 and dry["pruned_count"] == 0
    assert unverified_file.name in dry["unverified_skipped"]
    for keep in ("1", "3"):
        r_pr = _run_cli("prune", "--backup-dir", str(bak_dir), "--keep", keep, "--json")
        assert r_pr.returncode == 1 and not json.loads(r_pr.stdout)["ok"]
    assert all(Path(b["backup_path"]).exists() for b in (b2, b3, b4))
    assert unverified_file.exists()
    unverified_file.unlink()

    # Prune --keep 0 MUST FAIL (never wipe last verified backup)
    r_zero = _run_cli("prune", "--backup-dir", str(bak_dir), "--keep", "0", "--json")
    assert r_zero.returncode == 1
    assert json.loads(r_zero.stdout)["error"] == "invalid_retention"
    assert Path(b4["backup_path"]).exists()

    # Tamper latest backup -> CLI verify and verify-latest MUST exit 1
    Path(b4["backup_path"] + "-wal").write_bytes(b"sneaky-wal")
    assert _run_cli("verify", b4["backup_path"], "--json").returncode == 1
    assert _run_cli("verify-latest", "--backup-dir", str(bak_dir), "--json").returncode == 1
    Path(b4["backup_path"] + "-wal").unlink()

    # Orphan sidecar in backup_dir -> CLI verify-latest MUST exit 1 (ExecStartPost fails closed)
    cli_orphan = bak_dir / "rogue.sqlite3-wal"
    cli_orphan.write_bytes(b"orphan")
    r_orphan = _run_cli("verify-latest", "--backup-dir", str(bak_dir), "--json")
    assert r_orphan.returncode == 1
    assert "orphan_sidecar_present" in json.loads(r_orphan.stdout)["error_codes"]
    cli_orphan.unlink()

    # Test deploy/bin/surebet-bettracker-backup shell wrapper with isolated env file
    assert WRAPPER_SCRIPT.exists() and os.access(WRAPPER_SCRIPT, os.X_OK)
    wrap_baks = root / "wrapper_backups"
    db_path = root / "wrapper_db" / "tracker.sqlite3"
    _make_v1_betstore(db_path)
    env_file = root / "bt-backup.env"
    env_file.write_text(
        f"# test env\n"
        f"BETTRACKER_DB={db_path}\n"
        f"BETTRACKER_BACKUPS={wrap_baks}\n"
        f"BETTRACKER_BACKUP_RETENTION=3\n"
        f"BETTRACKER_BACKUP_MAX_AGE_HOURS=36\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)
    wrap_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "SUREBET_PYTHON": sys.executable,
        "BETTRACKER_BACKUP_ENV": str(env_file),
    }
    rw = subprocess.run(
        [str(WRAPPER_SCRIPT), "backup", "--json"],
        env=wrap_env,
        capture_output=True,
        text=True,
    )
    assert rw.returncode == 0, rw.stderr
    wres = json.loads(rw.stdout)
    assert wres["ok"] is True and wres["verified"] is True
    assert stat.S_IMODE(Path(wres["backup_path"]).lstat().st_mode) == 0o600
    for cmd in ([], ["backup"], ["predeploy"]):
        repeat = subprocess.run([str(WRAPPER_SCRIPT), *cmd], env=wrap_env, capture_output=True)
        assert repeat.returncode == 1 and b"backup_cooldown" in repeat.stderr
    repeat = _run_cli("backup", "--db", str(db_path), "--backup-dir", str(root / "other"), "--json")
    assert repeat.returncode == 1 and json.loads(repeat.stdout)["error"] == "backup_cooldown"
    assert list(wrap_baks.glob("*.sqlite3")) == [Path(wres["backup_path"])]

    rw_vl = subprocess.run(
        [str(WRAPPER_SCRIPT), "verify-latest", "--json"],
        env=wrap_env,
        capture_output=True,
        text=True,
    )
    assert rw_vl.returncode == 0, rw_vl.stderr
    assert json.loads(rw_vl.stdout)["ok"] is True

    rw_st = subprocess.run(
        [str(WRAPPER_SCRIPT), "status", "--strict", "--json"],
        env=wrap_env,
        capture_output=True,
        text=True,
    )
    assert rw_st.returncode == 0, rw_st.stderr
    assert json.loads(rw_st.stdout)["status"] == "healthy"

    # Wrapper spustený cez symlink (/usr/local/sbin) musí nájsť kód vydania, nie rodiča symlinku
    sbin = root / "sbin"
    sbin.mkdir(mode=0o700)
    wrapper_link = sbin / WRAPPER_SCRIPT.name
    wrapper_link.symlink_to(WRAPPER_SCRIPT)
    rw_link = subprocess.run(
        [str(wrapper_link), "verify-latest", "--json"],
        env=wrap_env,
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert rw_link.returncode == 0, rw_link.stderr
    assert json.loads(rw_link.stdout)["ok"] is True

    # Wrapper env parser must NOT execute shell command substitution inside env file
    sentinel = root / "must_not_exist_shell_exec"
    bad_env_file = root / "inject.env"
    bad_env_file.write_text(
        f"BETTRACKER_DB={db_path}\n"
        f"BETTRACKER_BACKUPS={wrap_baks}\n"
        f"BETTRACKER_BACKUP_RETENTION=$(touch {sentinel})\n",
        encoding="utf-8",
    )
    bad_env_file.chmod(0o600)
    rw_inj = subprocess.run(
        [str(WRAPPER_SCRIPT), "status", "--json"],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "SUREBET_PYTHON": sys.executable,
            "BETTRACKER_BACKUP_ENV": str(bad_env_file),
        },
        capture_output=True,
        text=True,
    )
    assert rw_inj.returncode == 0, rw_inj.stderr
    assert not sentinel.exists(), "env file must never execute shell commands"

    # Unresolved tempfile.TemporaryDirectory() works smoothly on macOS (/var -> /private/var)
    with tempfile.TemporaryDirectory(prefix="bt-unresolved-") as raw_td:
        td_path = Path(raw_td)
        db_path = root / "unresolved_db" / "tracker.sqlite3"
        _make_v1_betstore(db_path)
        res_unres = bt_backup.create_verified_backup(db_path, td_path / "baks", now_us=NOW_US)
        assert res_unres["ok"] is True
        st_unres = bt_backup.inspect_backup_readiness(td_path / "baks", now_us=NOW_US + 10_000_000)
        assert st_unres["status"] == "healthy" and st_unres["ready"] is True


def _test_deploy_templates() -> None:
    svc = SERVICE_UNIT.read_text(encoding="utf-8")
    tmr = TIMER_UNIT.read_text(encoding="utf-8")
    env_ex = ENV_EXAMPLE.read_text(encoding="utf-8")
    release = (REPO_ROOT / "deploy" / "bin" / "surebet-release").read_text(encoding="utf-8")
    install = (REPO_ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")

    assert (
        'ln -sfn "$ROOT/current/deploy/bin/surebet-bettracker-backup" /usr/local/sbin/surebet-bettracker-backup'
        in release
    )
    state_dirs = install.split("for d in ", 1)[1].split("; do", 1)[0].replace("\\\n", " ").split()
    assert {"bettracker", "bettracker-backups"} <= set(state_dirs), state_dirs
    config = dict(line.split("=", 1) for line in env_ex.splitlines() if line.startswith("BETTRACKER_"))
    writable = {Path(p.removeprefix("-")) for line in svc.splitlines() if line.startswith("ReadWritePaths=")
                for p in line.split("=", 1)[1].split()}
    assert writable == {Path(config["BETTRACKER_DB"]).parent, Path(config["BETTRACKER_BACKUPS"])}

    for directive in (
        "Type=oneshot",
        "User=surebet-server",
        "Group=surebet-server",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "IPAddressDeny=any",
        "surebet-bettracker-backup backup --scheduled",
        "surebet-bettracker-backup verify-latest",
        "--bettracker-backups",
    ):
        assert directive in svc, f"Missing {directive!r} in {SERVICE_UNIT.name}"

    for directive in (
        "PartOf=surebet-server.target",
        "OnCalendar=*-*-* 03:15:00 Europe/Bratislava",
        "Persistent=true",
        "Unit=surebet-server-bettracker-backup.service",
        "WantedBy=surebet-server.target",
    ):
        assert directive in tmr, f"Missing {directive!r} in {TIMER_UNIT.name}"

    for key in (
        "BETTRACKER_DB=",
        "BETTRACKER_BACKUPS=",
        "BETTRACKER_BACKUP_RETENTION=3\n",
        "BETTRACKER_BACKUP_MAX_AGE_HOURS=",
    ):
        assert key in env_ex, f"Missing {key!r} in {ENV_EXAMPLE.name}"


class BackupPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "source" / "book.sqlite3"
        self.dest = self.root / "copies"
        self.dest.mkdir(mode=0o700)
        schema.migrate(None, self.db, now=NOW_US)

    def take(self, now=NOW_US, **kwargs):
        return bt_backup.create_verified_backup(self.db, self.dest, now_us=now, **kwargs)

    def files(self):
        return {p.name: _sha(p) for p in self.dest.iterdir() if p.is_file()}

    def test_preview_contention_preserves_both_budgets_and_ledger_can_retry_immediately(self):
        now = limits.boundaries(NOW_US, "day")[0] + 300_000_000
        old = self.take(now - DAY_US)
        state = Path(str(self.db) + ".backup.json")
        original, previous = self.files(), _sha(state)
        started, release = threading.Event(), threading.Event()
        verify = bt_backup.verify_backup

        def held(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(10))
            return verify(*args, **kwargs)

        with Ledger(self.db, backup_dir=self.dest) as ledger, ThreadPoolExecutor(1) as pool:
            with patch.object(bt_backup, "verify_backup", held):
                preview = pool.submit(bt_backup.prune_backups, self.dest, db_path=self.db, dry_run=True, now_us=now)
                try:
                    self.assertTrue(started.wait(5))
                    ledger.daily_backup(now)
                    self.assertFalse(ledger.backed_up(now))
                    _expect_backup_error(lambda: self.take(now), "backup_busy")
                    self.assertEqual(self.files(), original)
                    record = json.loads(state.read_bytes())
                    with self.subTest(mode="scheduled"):
                        self.assertIsNone(record["scheduled"])
                    with self.subTest(mode="predeploy"):
                        self.assertEqual(record["predeploy"], [now - DAY_US])
                finally:
                    release.set()
                self.assertEqual(preview.result(timeout=5)["kept"], [old["filename"]])
            self.assertEqual(_sha(state), previous)
            ledger.daily_backup(now + 1)
            self.assertTrue(ledger.backed_up(now + 1))
            self.assertFalse(self.take(now + 2, scheduled=True)["created"])
            fresh = self.take(now + 3)
            self.assertTrue(fresh["created"] and ledger.backed_up(now + 3))
            self.assertEqual(ledger._backup.name, fresh["filename"])
            record = json.loads(state.read_bytes())
            self.assertEqual(record["scheduled"], now + 1)
            self.assertEqual(record["predeploy"], [now - DAY_US, now + 3])

    def test_nonprivate_destination_never_starts_either_limit(self):
        self.dest.chmod(0o755)
        with Ledger(self.db, backup_dir=self.dest) as ledger:
            ledger.daily_backup(NOW_US)
            for scheduled in (True, False):
                with self.subTest(scheduled=scheduled):
                    _expect_backup_error(lambda: self.take(scheduled=scheduled), "insecure_permissions")
            self.assertFalse(Path(str(self.db) + ".backup.json").exists())
            self.assertEqual(Path(str(self.db) + ".backup.lock").read_bytes(), b"")
            self.assertFalse(self.files())
            self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o755)
            self.dest.chmod(0o700)
            ledger.daily_backup(NOW_US + 1)
            self.assertTrue(ledger.backed_up(NOW_US + 1))
        self.assertTrue(self.take(NOW_US + 2)["created"])

    def test_preview_can_share_read_lock_but_excludes_publication(self):
        fd = os.open(self.dest, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            result = bt_backup.prune_backups(self.dest, db_path=self.db, dry_run=True)
            self.assertEqual(result["pruned"], [])
            _expect_backup_error(self.take, "backup_busy")
            self.assertFalse(Path(str(self.db) + ".backup.json").exists())
        finally:
            os.close(fd)
        self.assertTrue(self.take()["created"])

    def test_missing_component_cannot_redirect_creation_or_chmod_existing_target(self):
        loose = self.root / "loose"
        loose.mkdir()
        loose.chmod(0o755)
        missing = self.root / "absent"
        _expect_backup_error(lambda: bt_backup.create_verified_backup(
            self.db, missing / ".." / "loose", now_us=NOW_US), "invalid_path")
        self.assertFalse(missing.exists())
        self.assertEqual(stat.S_IMODE(loose.stat().st_mode), 0o755)
        self.assertFalse(Path(str(self.db) + ".backup.json").exists())

    def test_invalid_or_denied_destination_has_no_creation_side_effect(self):
        missing = self.root / "absent"
        alias = self.root / "link"
        alias.symlink_to(self.dest)
        state = Path(str(self.db) + ".backup.json")
        for dest, code in ((alias / "new", "symlink_rejected"), (self.db.parent, "same_as_db_dir"),
                           (missing, "missing_dir"), (self.db, "not_a_directory"), (state / "new", "invalid_path")):
            _expect_backup_error(lambda: bt_backup.create_verified_backup(
                self.db, dest, create_dir=dest != missing, now_us=NOW_US), code)
            self.assertFalse(state.exists())
        self.assertFalse((self.dest / "new").exists())
        self.assertTrue(self.take()["created"])
        _expect_backup_error(lambda: bt_backup.create_verified_backup(
            self.db, missing / "nested", now_us=NOW_US + 1), "backup_cooldown")
        self.assertFalse(missing.exists())

    def test_replaced_paths_during_locked_preflight_never_start_copy(self):
        check = bt_backup._sidecars_in_dir
        for path in (self.db, self.dest):
            def swap(directory, path=path):
                result = check(directory)
                original = path.rename(self.root / "original")
                if path == self.db:
                    shutil.copy2(original, path)
                else:
                    path.mkdir(mode=0o700)
                return result

            with patch.object(bt_backup, "_sidecars_in_dir", swap):
                _expect_backup_error(self.take)
                self.assertFalse(Path(str(self.db) + ".backup.json").exists())
                self.assertFalse(self.files())
            if path == self.db:
                path.unlink()
            else:
                path.rmdir()
            (self.root / "original").rename(path)
        self.assertTrue(self.take()["created"])

    def test_all_locks_held_from_preflight_through_rotation_and_ledger_stamp(self):
        def probe(fn):
            def checked(*args, **kwargs):
                for path, mode in ((Path(str(self.db) + ".lock"), fcntl.LOCK_EX),
                                   (Path(str(self.db) + ".backup.lock"), fcntl.LOCK_SH),
                                   (self.dest, fcntl.LOCK_SH)):
                    fd = os.open(path, os.O_RDONLY)
                    try:
                        with self.assertRaises(BlockingIOError, msg=f"{fn.__name__}: {path.name}"):
                            fcntl.flock(fd, mode | fcntl.LOCK_NB)
                    finally:
                        os.close(fd)
                return fn(*args, **kwargs)
            return checked

        with (Ledger(self.db, backup_dir=self.dest) as ledger,
              patch.object(limits, "_save", probe(limits._save)),
              patch.object(bt_backup, "_incomplete_operation", probe(bt_backup._incomplete_operation)),
              patch.object(bt_backup, "_publish_snapshot", probe(bt_backup._publish_snapshot)),
              patch.object(bt_backup, "verify_latest_backup", probe(bt_backup.verify_latest_backup)),
              patch.object(bt_backup, "_retention", probe(bt_backup._retention)),
              patch.object(bt_backup, "_retire", probe(bt_backup._retire)),
              patch.object(ledger, "_backup_stamp", probe(ledger._backup_stamp))):
            ledger.daily_backup(NOW_US)
            self.assertEqual(ledger._backup_created, NOW_US)
            fresh = self.take(NOW_US + 1)
            self.assertEqual(fresh["pruned"]["pruned_count"], 1)
        self.assertEqual(self.take(NOW_US + 2, scheduled=True)["filename"], fresh["filename"])

    def test_legacy_writer_excluded_both_directions_and_one_new_writer(self):
        lock = Path(str(self.db) + ".lock")
        lock.touch(mode=0o600)
        with lock.open("rb") as old:
            fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _expect_backup_error(lambda: self.take(), "backup_busy")
            self.assertFalse(self.files())
            with self.assertRaises(bt_backup.BetError):
                Ledger(self.db)
            fcntl.flock(old, fcntl.LOCK_UN)
            with Ledger(self.db, backup_dir=self.dest) as ledger:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(bt_backup.BetError):
                    Ledger(self.db)
                ledger.daily_backup(NOW_US)
                self.assertTrue(ledger.backed_up(NOW_US))
            self.assertTrue(self.take(NOW_US + 1)["created"])

    def test_immediate_read_after_online_predeploy_adopts_only_verified_receipt(self):
        now = NOW_US + 400_000_000
        with Ledger(self.db, backup_dir=self.dest, now=lambda: now) as ledger:
            ledger.daily_backup(NOW_US)
            old = ledger._backup
            result = self.take(now)
            self.assertFalse(old.exists())
            before = self.files()
            state = Path(str(self.db) + ".backup.json")
            stamp = state.stat()
            readiness = ledger.read("readiness")["backup"]
            self.assertTrue(readiness["verified"])
            self.assertEqual(readiness["latest_filename"], result["filename"])
            self.assertTrue(ledger.backed_up(now))
            self.assertEqual(ledger._backup.name, result["filename"])
            self.assertFalse(ledger.backed_up(now - 1))
            with patch.object(bt_backup, "verify_backup", side_effect=AssertionError("repeated restore")):
                ledger.daily_backup(now)
                self.assertTrue(ledger.backed_up(now + 1))
            self.assertEqual(state.stat().st_ino, stamp.st_ino)
            self.assertEqual(self.files(), before)
            broken = self.take(now + HOUR_US)
            Path(broken["backup_path"]).write_bytes(b"damaged")
            self.assertFalse(ledger.backed_up(now + HOUR_US))
            self.assertFalse(ledger.backed_up(now + DAY_US))
            self.assertEqual(len(list(self.dest.glob("*.sqlite3"))), 1)

    def test_busy_during_rotation_does_not_delay_adoption(self):
        rotating, release = threading.Event(), threading.Event()
        rotate = bt_backup._retention

        def held(*args, **kwargs):
            result = rotate(*args, **kwargs)
            rotating.set()
            self.assertTrue(release.wait(10))
            return result

        now = NOW_US + 5_000_000
        with Ledger(self.db, backup_dir=self.dest) as ledger, ThreadPoolExecutor(1) as pool:
            ledger.daily_backup(NOW_US)
            with patch.object(bt_backup, "_retention", held):
                future = pool.submit(self.take, now)
                try:
                    self.assertTrue(rotating.wait(5))
                    ledger.daily_backup(now)
                    self.assertFalse(ledger.backed_up(now))
                finally:
                    release.set()
                fresh = future.result()
            self.assertTrue(ledger.backed_up(now + 1))
            self.assertEqual(ledger._backup.name, fresh["filename"])

    def test_predeploy_in_other_target_preserves_both_receipts_and_one_budget(self):
        first = self.take(scheduled=True)
        primary = self.dest
        self.dest = self.root / "other"
        alternate = self.take(NOW_US + 1)
        self.dest = primary
        now = NOW_US + 2
        _expect_backup_error(lambda: self.take(now), "backup_cooldown")
        self.assertEqual(self.take(now, scheduled=True)["filename"], first["filename"])
        self.dest = self.root / "other" / ".." / "other"
        self.assertEqual(self.take(now, scheduled=True)["filename"], alternate["filename"])
        self.dest = self.root / "empty"
        _expect_backup_error(lambda: self.take(now, scheduled=True), "backup_daily_limit")
        self.take(now + HOUR_US)
        self.dest = primary
        last = self.take(now + 2 * HOUR_US)
        self.assertEqual(self.take(now + 2 * HOUR_US, scheduled=True)["filename"], last["filename"])
        self.dest = self.root / "other"
        _expect_backup_error(lambda: self.take(now + 3 * HOUR_US), "backup_daily_limit")
        self.assertEqual(self.take(now + 3 * HOUR_US, scheduled=True)["filename"], alternate["filename"])

    def test_directory_copy_cannot_inherit_receipt_but_rename_can(self):
        first = self.take(scheduled=True)
        original = self.dest.rename(self.root / "original")
        shutil.copytree(original, self.dest)
        _expect_backup_error(lambda: self.take(scheduled=True))
        self.dest = original
        self.assertEqual(self.take(scheduled=True)["filename"], first["filename"])

    def test_unconfirmed_publication_does_not_unlock_ledger_or_prune(self):
        with Ledger(self.db, backup_dir=self.dest) as ledger:
            ledger.daily_backup(NOW_US)
            original = self.files()
            save = limits._save

            def interrupt(path, state):
                if len(list(self.dest.glob("*.sqlite3"))) == 2:
                    raise OSError("interrupted before confirmation")
                save(path, state)

            with patch.object(limits, "_save", interrupt), self.assertRaises(OSError):
                self.take(NOW_US + 1)
            self.assertTrue(original.items() <= self.files().items())
            self.assertFalse(ledger.backed_up(NOW_US + 2))
            _expect_backup_error(lambda: self.take(NOW_US + 2, scheduled=True))
            _expect_backup_error(lambda: self.take(NOW_US + 2), "backup_cooldown")
            self.assertTrue(self.take(NOW_US + HOUR_US + 1)["created"])
            self.assertTrue(ledger.backed_up(NOW_US + HOUR_US + 1))

    def test_daily_bound_across_restart_and_timer(self):
        now = time.time_ns() // 1000
        with Ledger(self.db, backup_dir=self.dest) as ledger:
            ledger.daily_backup(now)
            self.assertTrue(ledger.backed_up(now))
            first = ledger._backup
            self.assertFalse(ledger.backed_up(now - 1))
        original = self.files()
        for _ in range(2):
            with Ledger(self.db, backup_dir=self.dest) as ledger:
                ledger.daily_backup(now)
                self.assertTrue(ledger.backed_up(now))
                self.assertEqual(ledger._backup, first)
        result = _run_cli("backup", "--scheduled", "--db", str(self.db),
                          "--backup-dir", str(self.dest), "--json")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)["created"])
        self.assertEqual(self.files(), original)
        first.write_bytes(b"damaged")
        damaged = self.files()
        with Ledger(self.db, backup_dir=self.dest) as ledger:
            ledger.daily_backup(now)
            self.assertFalse(ledger.backed_up(now))
        self.assertEqual(self.files(), damaged)

    def test_future_and_clock_rollback_never_unlock(self):
        self.take()
        status = bt_backup.inspect_backup_readiness(self.dest, now_us=NOW_US - 1)
        self.assertFalse(status["ready"] or status["exposure_unlocked"])
        self.assertFalse(bt_backup.verify_latest_backup(self.dest, now_us=NOW_US - 1)["ok"])
        _expect_backup_error(lambda: self.take(NOW_US - DAY_US), "backup_clock")
        _expect_backup_error(lambda: self.take(NOW_US - 1, scheduled=True), "backup_clock")

    def test_backup_cannot_be_redated_as_a_predeploy_source(self):
        old = self.take()
        original = self.files()
        _expect_backup_error(lambda: bt_backup.create_verified_backup(
            old["backup_path"], self.root / "other", now_us=NOW_US + 5 * DAY_US), "invalid_source_db")
        self.assertEqual(self.files(), original)

    def test_calendar_rollover_does_not_reset_cooldown_or_trust_a_clock_jump(self):
        # 21:50 UTC, ten minutes before local summer midnight.
        before = NOW_US + 6 * HOUR_US + 2600_000_000
        with patch.object(limits, "_boot_clock", return_value=["boot", 0]):
            self.take(before)
            _expect_backup_error(lambda: self.take(before + HOUR_US // 2), "backup_cooldown")
        with patch.object(limits, "_boot_clock", return_value=["boot", DAY_US]):
            _expect_backup_error(lambda: self.take(before + DAY_US), "backup_clock")

    def test_predeploy_does_not_prune_same_named_foreign_source(self):
        first = self.take()
        self.db = self.root / "other" / self.db.name
        schema.migrate(None, self.db, now=NOW_US)
        other = self.take(NOW_US + HOUR_US)
        self.assertIn(first["filename"], other["pruned"]["unverified_skipped"])
        self.assertTrue(Path(first["backup_path"]).exists())

    def test_preview_requires_source_and_skips_foreign_inode(self):
        foreign = self.take()
        self.db = self.root / "other" / self.db.name
        schema.migrate(None, self.db, now=NOW_US)
        mine = self.take(NOW_US + HOUR_US)
        before = self.files()
        args = ("prune", "--backup-dir", str(self.dest), "--dry-run", "--json")
        no_source = _run_cli(*args, env_extra={"BETTRACKER_DB": ""})
        self.assertNotEqual(no_source.returncode, 0)
        preview = _run_cli(*args, "--db", str(self.db))
        self.assertEqual(preview.returncode, 0)
        result = json.loads(preview.stdout)
        self.assertEqual(result["kept"], [mine["filename"]])
        self.assertEqual(result["pruned"], [])
        self.assertEqual(result["unverified_skipped"], [foreign["filename"]])
        self.assertEqual(before, self.files())

    def test_preview_does_not_create_source_wal_or_attempt_state(self):
        before = {p.name: _sha(p) for p in self.db.parent.iterdir()}
        result = bt_backup.prune_backups(self.dest, db_path=self.db, dry_run=True)
        self.assertEqual(result["pruned"], [])
        self.assertEqual(before, {p.name: _sha(p) for p in self.db.parent.iterdir()})

    def test_history_failure_does_not_blame_or_suggest_moving_good_latest(self):
        old = self.take(NOW_US - DAY_US)
        latest = self.take()
        Path(old["meta_path"]).write_text("{}")
        st = bt_backup.inspect_backup_readiness(self.dest, now_us=NOW_US, verify_all=True)
        self.assertFalse(st["ready"] or st["last_verify_ok"])
        self.assertIn("history_verification_failed", st["error_codes"])
        self.assertTrue(st["last_verify_result"]["ok"])
        self.assertEqual(st["last_verify_errors"], [])
        self.assertEqual(st["latest_verified_backup"], latest["filename"])
        self.assertEqual([x["filename"] for x in st["history_failures"]], [old["filename"]])
        self.assertTrue(st["history_failures"][0]["error_codes"])
        self.assertNotIn(latest["filename"], str(st["remediation"]))
        self.assertTrue(all(not item["command"] for item in st["remediation"]))
        self.assertTrue(bt_backup.inspect_backup_readiness(self.dest, now_us=NOW_US)["ready"])
        self.assertEqual(_run_cli("status", "--backup-dir", str(self.dest), "--strict",
                                  "--verify-all", "--json").returncode, 1)

    def test_retirement_io_failure_keeps_complete_original_bundles(self):
        old = self.take()
        original = self.files()
        unlink = Path.unlink

        def fail_manifest(path, *args, **kwargs):
            if path == Path(old["manifest_path"]):
                raise OSError("interrupted rotation")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_manifest):
            _expect_backup_error(lambda: self.take(NOW_US + HOUR_US), "prune_failed")
        self.assertTrue(original.items() <= self.files().items())
        self.assertEqual(len(list(self.dest.glob("*.sqlite3"))), 2)
        self.assertTrue(bt_backup.inspect_backup_readiness(
            self.dest, now_us=NOW_US + HOUR_US, verify_all=True)["ready"])
        _expect_backup_error(lambda: self.take(NOW_US + HOUR_US + 1), "backup_cooldown")

    def test_interrupted_rotation_preserves_evidence_and_blocks_new_writes(self):
        with Ledger(self.db, backup_dir=self.dest) as ledger:
            ledger.daily_backup(NOW_US)
            original = self.files()
            stage = self.dest / ".bt-retire-interrupted"
            stage.mkdir(mode=0o700)
            self.assertFalse(ledger.backed_up(NOW_US))
            self.assertFalse(bt_backup.verify_latest_backup(self.dest)["ok"])
            self.assertFalse(bt_backup.inspect_backup_readiness(self.dest, verify_all=True, now_us=NOW_US)["ready"])
            _expect_backup_error(lambda: self.take(NOW_US + HOUR_US), "backup_incomplete")
            self.assertEqual(json.loads(Path(str(self.db) + ".backup.json").read_bytes())["predeploy"], [])
            self.assertTrue(stage.is_dir())
            self.assertEqual(original, self.files())

    def test_scheduled_recheck_requires_current_source_and_does_not_retimestamp(self):
        first = self.take()
        second = self.take(NOW_US + HOUR_US, scheduled=True)
        self.assertEqual(second["created_us"], first["created_us"])
        self.assertFalse(second["created"])
        self.assertIsNone(second["pruned"])
        original = self.files()
        self.db.rename(self.db.with_suffix(".offline"))
        schema.migrate(None, self.db, now=NOW_US + HOUR_US)
        _expect_backup_error(lambda: self.take(NOW_US + HOUR_US, scheduled=True), "backup_verification_failed")
        self.assertEqual(original, self.files())

    def test_schedule_does_not_rearm_on_the_day_of_an_existing_legacy_copy(self):
        day = limits.boundaries(NOW_US, "day")[0]
        old = self.dest / f"bettracker-{day}-{uuid.uuid4()}.sqlite"
        schema.backup(self.db, old)
        os.utime(old, ns=(NOW_US * 1000,) * 2)
        original = self.files()
        _expect_backup_error(lambda: self.take(NOW_US + HOUR_US, scheduled=True), "backup_daily_limit")
        self.assertEqual(original, self.files())

    def test_legacy_daily_retention_does_not_promote_a_touched_snapshot(self):
        day = limits.boundaries(NOW_US, "day")[0]
        old = self.dest / f"bettracker-{day}-{uuid.uuid4()}.sqlite"
        schema.backup(self.db, old)
        os.utime(old, ns=((NOW_US + DAY_US) * 1000,) * 2)
        self.assertFalse(bt_backup.inspect_backup_readiness(self.dest, now_us=NOW_US + DAY_US)["ready"])
        os.utime(old, ns=(NOW_US * 1000,) * 2)
        self.assertTrue(bt_backup.inspect_backup_readiness(self.dest, now_us=NOW_US)["ready"])
        for i in range(1, 4):
            self.take(NOW_US + i * DAY_US)
        self.assertFalse(old.exists() or bt_backup.manifest_path_for(old).exists())

    def test_changed_new_file_during_history_check_blocks_pruning(self):
        for i in range(3):
            self.take(NOW_US + i * DAY_US)
        original = self.files()
        verify = bt_backup.verify_backup

        def verify_and_change_newest(path, **kwargs):
            result = verify(path, **kwargs)
            if Path(path).name in original:
                newest, = (p for p in self.dest.glob("*.sqlite3") if p.name not in original)
                newest.write_bytes(b"damaged")
            return result

        with patch.object(bt_backup, "verify_backup", verify_and_change_newest):
            _expect_backup_error(lambda: self.take(NOW_US + 3 * DAY_US))
        self.assertTrue(original.items() <= self.files().items())

    def test_first_lock_open_without_committed_attempt_is_recoverable(self):
        # The process creating the lock inode can be preempted before flock.
        self.db.with_name(self.db.name + ".backup.lock").touch(mode=0o600)
        self.assertTrue(self.take()["created"])

    def test_failed_attempts_consume_persistent_budget(self):
        with patch.object(bt_backup, "_materialize_online_backup", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.take()
        _expect_backup_error(lambda: self.take(NOW_US + HOUR_US - 1), "backup_cooldown")
        self.take(NOW_US + HOUR_US)
        last = self.take(NOW_US + 2 * HOUR_US)
        # Neither deleting the result nor changing destination resets admission.
        Path(last["backup_path"]).unlink()
        self.dest = self.root / "elsewhere"
        _expect_backup_error(lambda: self.take(NOW_US + 4 * HOUR_US), "backup_daily_limit")
        self.assertTrue(self.take(NOW_US + DAY_US)["created"])

    def test_failed_schedule_never_reports_yesterday_as_today(self):
        old = self.take()
        with patch.object(bt_backup, "_materialize_online_backup", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.take(NOW_US + DAY_US, scheduled=True)
        _expect_backup_error(lambda: self.take(NOW_US + DAY_US + HOUR_US, scheduled=True),
                             "backup_daily_limit")
        self.assertEqual(list(self.dest.glob("*.sqlite3")), [Path(old["backup_path"])])

    def test_concurrent_process_cannot_pass_lock_or_reuse_previous_backup(self):
        started = threading.Event()
        release = threading.Event()
        real_copy = bt_backup._materialize_online_backup

        def held(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(15))
            return real_copy(*args, **kwargs)

        with patch.object(bt_backup, "_materialize_online_backup", held), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.take, time.time_ns() // 1000)
            try:
                self.assertTrue(started.wait(5))
                competing = _run_cli("backup", "--db", str(self.db),
                                     "--backup-dir", str(self.root / "another"), "--json")
                self.assertEqual(competing.returncode, 1)
                self.assertEqual(json.loads(competing.stdout)["error"], "backup_busy")
            finally:
                release.set()
            self.assertTrue(first.result()["ok"])

    def test_retention_uses_distinct_local_days_and_full_verification(self):
        # 22:00 UTC in June is the next day in Bratislava. A second
        # predeploy snapshot that night must not evict a different day.
        old = self.take(NOW_US - 4 * DAY_US)
        invalid = self.take(NOW_US - 3 * DAY_US)
        corrupt = Path(invalid["backup_path"])
        data = bytearray(corrupt.read_bytes())
        data[-1] ^= 1
        corrupt.write_bytes(data)
        second = self.take()
        third = self.take(NOW_US + 7 * HOUR_US)
        fourth = self.take(NOW_US + 8 * HOUR_US)
        self.assertEqual(set(fourth["pruned"]["kept"]),
                         {old["filename"], second["filename"], fourth["filename"]})
        self.assertEqual(fourth["pruned"]["pruned"], [third["filename"]])
        self.assertTrue(corrupt.exists())
        self.assertFalse(bt_backup.inspect_backup_readiness(
            self.dest, now_us=NOW_US + 9 * HOUR_US, verify_all=True)["ready"])
        self.assertTrue(self.db.exists())

    def test_no_prune_without_new_fully_verified_publication(self):
        for i in range(3):
            self.take(NOW_US + i * DAY_US)
        old = self.files()
        rogue = self.dest / "unknown.sqlite-wal"
        rogue.touch()
        state = Path(str(self.db) + ".backup.json")
        before = _sha(state)
        _expect_backup_error(lambda: self.take(NOW_US + 3 * DAY_US), "sidecar_present")
        self.assertEqual(_sha(state), before)
        self.assertTrue(rogue.exists())
        rogue.unlink()
        with patch.object(bt_backup, "verify_latest_backup", return_value={"ok": False}):
            _expect_backup_error(lambda: self.take(NOW_US + 4 * DAY_US))
        self.assertTrue(old.items() <= self.files().items())
        _expect_backup_error(lambda: bt_backup.prune_backups(self.dest))
        self.assertTrue(old.items() <= self.files().items())

    def test_invalid_state_and_obsolete_retention_fail_closed(self):
        for value in (1, 14, 9223372036854775807):
            _expect_backup_error(lambda: self.take(retention=value), "invalid_retention")
        self.take()
        old = self.files()
        state = self.db.with_name(self.db.name + ".backup.json")
        for bad in (b"", b"{}", b'{"scheduled_us":false}'):
            state.write_bytes(bad)
            _expect_backup_error(lambda: self.take(NOW_US + DAY_US), "backup_state_invalid")
        state.unlink()
        _expect_backup_error(lambda: self.take(NOW_US + DAY_US), "backup_state_invalid")
        self.assertEqual(self.files(), old)


def run() -> None:
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(BackupPolicy))
    if not result.wasSuccessful():
        raise SystemExit(1)
    raw_tmp = tempfile.mkdtemp(prefix="bt-backup-tests-")
    root = Path(raw_tmp).resolve()
    os.chmod(root, 0o700)
    try:
        _test_v1_betstore_backup_and_verify(root)
        _test_v2_live_wal_and_schema_compat(root)
        _test_tampering_sidecars_and_corruption(root)
        _test_private_permissions_and_ownership(root)
        _test_inspect_backup_readiness(root)
        _test_cli_and_prune_and_wrapper(root)
        _test_deploy_templates()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("BetTracker backup automation, immutable restore verifier & readiness tests: OK")


if __name__ == "__main__":
    run()
