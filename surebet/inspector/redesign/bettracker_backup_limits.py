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


def _lock(fd, mode=fcntl.LOCK_EX):
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise BackupError("backup_busy", 409, "Zálohu blokuje súbežný proces alebo starý Inspector.") from exc


@contextmanager
def _locked_file(path, mode=fcntl.LOCK_EX, *, create=True):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    try:
        _check_file(os.fstat(fd))
        _lock(fd, mode)
        yield fd
    finally:
        os.close(fd)


def _legacy_fence(source, *, create=True):
    # Legacy Ledger holds EX here for its entire lifetime and ignores backup.lock.
    return _locked_file(str(source) + ".lock", fcntl.LOCK_SH, create=create)


@contextmanager
def ledger_writer(source):
    """Exclude old writers and serialize all new ones, including during startup."""
    with _legacy_fence(source), _locked_file(str(source) + ".writer.lock"):
        yield


@contextmanager
def locked_destination(directory, *, read_only=False):
    """Only previews may share the directory. All publishers need exclusive access."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _lock(fd, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        st = os.fstat(fd)
        if not os.path.samestat(st, directory.lstat()):
            raise BackupError("backup_busy", 409, "Adresár záloh sa počas zamykania zmenil.")
        yield [st.st_dev, st.st_ino]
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
            return {"scheduled": None, "predeploy": [], "proofs": [], "clock": None}
        raise _invalid() from None
    _check_file(st)
    if st.st_size > 4096:
        raise _invalid()
    try:
        state = json.loads(path.read_bytes())
        scheduled, attempts, proofs, clock = (state[k] for k in ("scheduled", "predeploy", "proofs", "clock"))
        if scheduled is not None and (type(scheduled) is not int or scheduled < 0):
            raise _invalid()
        if (not isinstance(attempts, list) or len(attempts) > PREDEPLOY_LIMIT
                or any(type(t) is not int or t < 0 for t in attempts)
                or any(b - a < COOLDOWN_US for a, b in zip(attempts, attempts[1:]))
                or (scheduled is None and not attempts)):
            raise _invalid()
        if not isinstance(proofs, list) or len(proofs) > PREDEPLOY_LIMIT + 1:
            raise _invalid()
        destinations = set()
        for proof in proofs:
            dest = proof["destination"]
            if (not isinstance(dest, list) or len(dest) != 2 or not all(type(v) is int for v in dest)
                    or tuple(dest) in destinations or type(proof["created_us"]) is not int
                    or proof["created_us"] not in [scheduled, *attempts]
                    or type(proof["device"]) is not int or type(proof["inode"]) is not int
                    or not isinstance(proof["filename"], str) or not isinstance(proof["sha256"], str)):
                raise _invalid()
            destinations.add(tuple(dest))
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
def admission(source: Path, destination: Path, now: int, *, scheduled: bool, recheck_only=False):
    """Hold the source locks and return either a receipt or a deferred reservation.

    Check eligibility before creating a destination. The caller must lock and
    validate it before calling reserve(), which durably charges the attempt
    and returns the confirmation callback. Never replace the lock inode.
    """
    path = source.with_name(source.name + ".backup.json")
    lock = source.with_name(source.name + ".backup.lock")
    with (_legacy_fence(source, create=not recheck_only),
          _locked_file(lock, create=not recheck_only) as fd):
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
        # A receipt is local to the directory inode. Quotas remain source-wide.
        proofs = [p for p in state["proofs"] if p["created_us"] >= start]
        if scheduled and proofs and destination.exists():
            st = destination.lstat()
            for proof in proofs:
                if proof["destination"] == [st.st_dev, st.st_ino]:
                    yield proof, None
                    return
        if recheck_only:
            raise BackupError("backup_unconfirmed", 409, "Chýba dnešný doklad pre tento adresár.")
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
        state["proofs"] = proofs
        state["clock"] = clock

        def confirm(receipt):
            others = [p for p in proofs if p["destination"] != receipt["destination"]]
            _save(path, dict(state, proofs=[*others, receipt]))

        def reserve():
            _save(path, state)
            if first:
                if os.write(fd, b"1") != 1:
                    raise _invalid()
                os.fsync(fd)
            return confirm

        yield None, reserve
