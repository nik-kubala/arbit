"""Admission shared by the Ledger, timer and predeploy CLI, including failed attempts."""
from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .bettracker_reports import boundaries
from .bettracker_store import BetError

PREDEPLOY_LIMIT = 3
COOLDOWN_US = 3_600_000_000


class BackupError(BetError):
    """Structured error raised by backup creation, pruning, or path validation."""


def _invalid():
    return BackupError("backup_state_invalid", 409, "Neplatný stav limitov záloh; vyžaduje kontrolu.")


def _check_file(st):
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1):
        raise _invalid()


def _lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise BackupError("backup_busy", 409, "Záloha už prebieha.") from exc


@contextmanager
def locked_destination(directory):
    """Serialize retention even if two different sources use the same directory."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _lock(fd)
        yield
    finally:
        os.close(fd)


def _boot_clock():
    # Linux CLOCK_BOOTTIME includes suspend. A wall clock jump within one
    # boot must not mint another day's quota. No machine identifier is logged.
    if not hasattr(time, "CLOCK_BOOTTIME"):
        return None
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    return [boot, (time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) // 1000]


def _load(path, first):
    try:
        st = path.lstat()
    except FileNotFoundError:
        if first:
            return {"scheduled": None, "predeploy": [], "proof": None, "clock": None}
        raise _invalid() from None
    _check_file(st)
    if st.st_size > 4096:
        raise _invalid()
    try:
        state = json.loads(path.read_bytes())
        scheduled, attempts, proof, clock = (state[k] for k in ("scheduled", "predeploy", "proof", "clock"))
        if scheduled is not None and (type(scheduled) is not int or scheduled < 0):
            raise _invalid()
        if (not isinstance(attempts, list) or len(attempts) > PREDEPLOY_LIMIT
                or any(type(t) is not int or t < 0 for t in attempts)
                or any(b - a < COOLDOWN_US for a, b in zip(attempts, attempts[1:]))
                or (scheduled is None and not attempts)):
            raise _invalid()
        if proof is not None and (not isinstance(proof, dict) or type(proof.get("created_us")) is not int
                                  or proof["created_us"] not in [scheduled, *attempts]):
            raise _invalid()
        if clock is not None and (not isinstance(clock, list) or len(clock) != 2
                                  or not isinstance(clock[0], str) or type(clock[1]) is not int):
            raise _invalid()
        return state
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise _invalid() from exc


def _save(path, state):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".bt-limit-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(state, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def admission(source: Path, now: int, *, scheduled: bool):
    """Reserve durably before any copy. Never replace the inode carrying flock.

    The lock also distinguishes first use from a missing attempt record.
    Both live beside the source: --backup-dir cannot buy another quota.
    """
    path = source.with_name(source.name + ".backup.json")
    lock = source.with_name(source.name + ".backup.lock")
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT
    fd = os.open(lock, flags, 0o600)
    try:
        _check_file(os.fstat(fd))
        _lock(fd)
        # A concurrent opener can acquire flock before the creator. Initialize
        # under the lock and only mark it used after the first durable reservation.
        marker = os.read(fd, 2)
        if marker not in (b"", b"1"):
            raise _invalid()
        first = not marker
        state = _load(path, first)
        start, _ = boundaries(now, "day")
        daily, attempts = state["scheduled"], state["predeploy"]
        clock, prev = _boot_clock(), state["clock"]
        if (now < max([daily or 0, *attempts])
                or (clock and prev and clock[0] == prev[0] and abs(clock[1] - prev[1]) > 300_000_000)):
            raise BackupError("backup_clock", 409, "Čas sa posunul; pred zálohou over hodiny.")
        proof = state["proof"]
        if scheduled and proof is not None and proof["created_us"] >= start:
            # Only daily readiness may re-verify a same-day proof. A deploy
            # must always get a new snapshot or fail.
            yield proof, None
            return
        if scheduled:
            if daily is not None and daily >= start:
                raise BackupError("backup_daily_limit", 409, "Dnešný plánovaný pokus už prebehol.")
            state["scheduled"] = now
        else:
            if sum(t >= start for t in attempts) >= PREDEPLOY_LIMIT:
                raise BackupError("backup_daily_limit", 409, "Vyčerpaný denný limit záloh pred nasadením.")
            if attempts and now - attempts[-1] < COOLDOWN_US:
                raise BackupError("backup_cooldown", 409, "Od pokusu o zálohu pred nasadením neprešla hodina.")
            state["predeploy"] = [*attempts, now][-PREDEPLOY_LIMIT:]
        if proof and proof["created_us"] < start:
            state["proof"] = None
        state["clock"] = clock
        _save(path, state)
        if first:
            if os.write(fd, b"1") != 1:
                raise _invalid()
            os.fsync(fd)

        def confirm(receipt):
            _save(path, dict(state, proof=receipt))

        yield None, confirm
    finally:
        os.close(fd)
