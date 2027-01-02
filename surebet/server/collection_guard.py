"""Stráž prevádzkového zberu. Chýbajúca metrika je STOP, nie nula."""
from __future__ import annotations

import math
import os
import re
import socket
import sys
import time
from pathlib import Path
from typing import NamedTuple

APPROVAL = Path("/run/surebet-server/live-approved")
EXEC_ACTIVE = Path("/run/surebet-phase-b-exec-guard/active")
MIN_AVAILABLE_GIB = 8
SAMPLE_INTERVAL_SEC = 3
# R21.1: Calibrated for 6-core non-HT proxmox2 hosting 7/7 prematch scrapers + ArbSearch
# (~15-22% baseline CPU PSI) alongside a single bounded Phase B VNC/check-session browser
# (~25-35% peak, full PSI 0.00%). Preserves strict overload protection (42%x8=24s / 60% immediate,
# MemAvailable >= 8 GiB, memory PSI 3%x3 / 5% immediate, and zero swap-out).
MAX_CPU_PSI, CPU_PSI_SAMPLES, SEVERE_CPU_PSI = 42.0, 8, 60.0
MAX_MEMORY_PSI, MEMORY_PSI_SAMPLES, SEVERE_MEMORY_PSI = 3.0, 3, 5.0


class Sample(NamedTuple):
    available_kib: int
    cpu_some_10: float
    memory_some_10: float
    swap_out: int


def read_sample(proc: Path = Path("/proc")) -> Sample:
    def field(path: str, key: str) -> list[str]:
        row, = (line.split() for line in (proc / path).read_text(encoding="ascii").splitlines()
                if line.lstrip().startswith(key))
        if row[0] != key or len(row) < 2:
            raise ValueError(f"{path}: neplatné {key}")
        return row[1:]

    def psi(resource: str) -> float:
        fields = field(f"pressure/{resource}", "some")
        avg, = (item for item in fields if item.startswith("avg10="))
        if not re.fullmatch(r"avg10=[0-9]+(?:\.[0-9]+)?", avg):
            raise ValueError(f"{resource}: chýba avg10")
        value = float(avg[6:])
        if not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError(f"{resource}: neplatné avg10")
        return value

    ram, unit = field("meminfo", "MemAvailable:")
    count, = field("vmstat", "pswpout")
    if unit != "kB" or not ram.isdigit() or not count.isdigit():
        raise ValueError("neplatné MemAvailable alebo pswpout")
    return Sample(int(ram), psi("cpu"), psi("memory"), int(count))


class Guard:
    def __init__(self, initial_swap: int) -> None:
        self.initial_swap = initial_swap
        self.cpu_violations = self.memory_violations = 0

    def stop_reason(self, sample: Sample) -> str | None:
        if sample.available_kib < MIN_AVAILABLE_GIB * 1024**2:
            return f"MemAvailable {sample.available_kib / 1024**2:.2f} GiB < {MIN_AVAILABLE_GIB} GiB"
        if sample.cpu_some_10 >= SEVERE_CPU_PSI:
            return f"CPU PSI some avg10 {sample.cpu_some_10:g}% ≥ {SEVERE_CPU_PSI:g}%"
        if sample.memory_some_10 >= SEVERE_MEMORY_PSI:
            return f"memory PSI some avg10 {sample.memory_some_10:g}% ≥ {SEVERE_MEMORY_PSI:g}%"
        if sample.swap_out != self.initial_swap:
            return f"swap-out pswpout {self.initial_swap} → {sample.swap_out}"
        self.cpu_violations = self.cpu_violations + 1 if sample.cpu_some_10 >= MAX_CPU_PSI else 0
        self.memory_violations = self.memory_violations + 1 if sample.memory_some_10 >= MAX_MEMORY_PSI else 0
        if self.cpu_violations >= CPU_PSI_SAMPLES:
            return f"CPU PSI some avg10 ≥ {MAX_CPU_PSI:g}% ({self.cpu_violations} vzoriek)"
        if self.memory_violations >= MEMORY_PSI_SAMPLES:
            return f"memory PSI some avg10 ≥ {MAX_MEMORY_PSI:g}% ({self.memory_violations} vzoriek)"
        return None


def main() -> int:
    try:
        sample = read_sample()
        guard = Guard(sample.swap_out)
        reason = guard.stop_reason(sample)
        if reason:
            raise ValueError(reason)
        print(f"Zdroje hostiteľa OK: {sample}; vzorka každé {SAMPLE_INTERVAL_SEC} s; "
              f"CPU PSI {MAX_CPU_PSI:g}% ×{CPU_PSI_SAMPLES} / {SEVERE_CPU_PSI:g}% okamžite; "
              f"memory PSI {MAX_MEMORY_PSI:g}% ×{MEMORY_PSI_SAMPLES} / {SEVERE_MEMORY_PSI:g}% okamžite; "
              f"MemAvailable ≥ {MIN_AVAILABLE_GIB} GiB", flush=True)
        if sys.argv[1:] == ["--check"]:
            return 0
        if sys.argv[1:]:
            raise ValueError("podporované je len --check")
        address = os.environ["NOTIFY_SOCKET"]
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            notify.connect(address)
            if not APPROVAL.is_file():
                raise ValueError("chýba schválenie prevádzkového zberu")
            notify.sendall(b"READY=1\nWATCHDOG=1")
            try:
                while APPROVAL.is_file():
                    time.sleep(SAMPLE_INTERVAL_SEC)
                    if not APPROVAL.is_file():
                        break
                    reason = guard.stop_reason(read_sample())
                    if reason:
                        raise ValueError(reason)
                    notify.sendall(b"WATCHDOG=1")
            finally:
                # Zablokuj nové RPC pred logovaním a ukončovaním interpretera.
                # Pri SIGKILL alebo chybe zápisu ostáva väzba na /proc a ExecStopPost.
                try:
                    if os.readlink(EXEC_ACTIVE) == f"/proc/{os.getpid()}/task":
                        EXEC_ACTIVE.unlink()
                except OSError:
                    pass
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"STOP prevádzkového zberu: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
