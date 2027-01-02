"""Väzba exec brokera na jednu generáciu guardu. Bez prístupu k dátam zberu."""
from __future__ import annotations

import os
from pathlib import Path
import select
import socket
import stat
import threading
import time


RUN = Path("/run")
ACTIVE = RUN / "surebet-phase-b-exec-guard/active"
DRAIN_SECONDS = 150


def emergency() -> bool:
    """Intent vznikne pred čakaním správcu na zámok aj pri núdzovom STOP."""
    try:
        return any(name.startswith("surebet-phase-b-exec-stop.pending") for name in os.listdir(RUN))
    except OSError:
        return True


def _identity(path: Path):
    try:
        link = path.lstat()
        task = path.stat()
        if path == ACTIVE and (not stat.S_ISLNK(link.st_mode)
                               or not os.path.samestat(link, path.with_name("admitted").lstat())):
            return None
        if stat.S_ISDIR(task.st_mode):
            return link.st_dev, link.st_ino, link.st_ctime_ns, task.st_dev, task.st_ino
    except OSError:
        pass
    return None


class GuardLease:
    """Strata alebo zámena guardu uzavrie prijímanie až do konca procesu."""

    def __init__(self, path: Path):
        self.path = path
        self.identity = _identity(path)
        self.deadline = None
        self._lock = threading.Lock()

    def lost(self) -> bool:
        with self._lock:
            if self.deadline is None and (not self.identity or _identity(self.path) != self.identity):
                self.deadline = time.monotonic() + DRAIN_SECONDS
            return self.deadline is not None


def notify(message: bytes) -> None:
    address = os.environ["NOTIFY_SOCKET"]
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message, address)


def wait_drain(exited, extend) -> None:
    # Explicitné zastavenie pri živom guarde pokračuje priamo na SIGTERM.
    # Pri automatickom STOP ostáva socket vďaka After= dostupný aj pre ďalšie RPC.
    if _identity(ACTIVE) is not None:
        return
    deadline = time.monotonic() + DRAIN_SECONDS
    next_extend = 0.0
    while not emergency() and (now := time.monotonic()) < deadline:
        if now >= next_extend:
            extend()
            next_extend = now + 5
        if exited(0.1):
            return


def main() -> None:
    """Neprivilegovaný ExecStop. Bez MAINPID alebo pri chybe nepredlžuj STOP."""
    if not os.environ.get("MAINPID"):
        return
    try:
        fd = os.pidfd_open(int(os.environ["MAINPID"]))
    except ProcessLookupError:
        return
    try:
        wait_drain(lambda timeout: select.select([fd], [], [], timeout)[0],
                   lambda: notify(b"EXTEND_TIMEOUT_USEC=15000000"))
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
