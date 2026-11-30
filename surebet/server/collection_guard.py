"""Stráž prevádzkového zberu. Chýbajúca metrika je STOP, nie nula."""
from __future__ import annotations

import math
import os
import socket
import sys
import time
from pathlib import Path
from typing import NamedTuple

APPROVAL = Path("/run/surebet-server/live-approved")
# Prahy STOP prevádzkového zberu; tieňové porovnanie Inspectora (inspector/compare.py) sa pozastaví skôr.
MIN_AVAILABLE_GIB = 12
MAX_CPU_PSI = 20.0
MAX_MEMORY_PSI = 1.0


class Sample(NamedTuple):
    available_kib: int
    cpu_some_10: float
    memory_some_10: float
    swap_out: int


def read_sample(proc: Path = Path("/proc")) -> Sample:
    def field(path: str, key: str) -> str:
        for line in (proc / path).read_text().splitlines():
            name, _, value = line.partition(" ")
            if name == key and value.strip():
                return value.split()[0]
        raise ValueError(f"{path}: chýba {key}")

    def psi(resource: str) -> float:
        avg = field(f"pressure/{resource}", "some")
        if not avg.startswith("avg10="):
            raise ValueError(f"{resource}: chýba avg10")
        value = float(avg[6:])
        if not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError(f"{resource}: neplatné avg10")
        return value

    return Sample(int(field("meminfo", "MemAvailable:")), psi("cpu"), psi("memory"),
                  int(field("vmstat", "pswpout")))


def stop_reason(sample: Sample, initial_swap: int) -> str | None:
    if sample.available_kib < MIN_AVAILABLE_GIB * 1024**2:
        return f"MemAvailable {sample.available_kib / 1024**2:.2f} GiB < {MIN_AVAILABLE_GIB} GiB"
    if sample.cpu_some_10 >= MAX_CPU_PSI:
        return f"CPU PSI some avg10 {sample.cpu_some_10}% ≥ {MAX_CPU_PSI:g}%"
    if sample.memory_some_10 >= MAX_MEMORY_PSI:
        return f"memory PSI some avg10 {sample.memory_some_10}% ≥ {MAX_MEMORY_PSI:g}%"
    if sample.swap_out != initial_swap:
        return f"swap-out pswpout {initial_swap} → {sample.swap_out}"
    return None


def main() -> int:
    try:
        sample = read_sample()
        initial_swap = sample.swap_out
        reason = stop_reason(sample, initial_swap)
        if reason:
            raise ValueError(reason)
        print(f"Zdroje hostiteľa OK: {sample}", flush=True)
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
            while APPROVAL.is_file():
                time.sleep(2)
                reason = stop_reason(read_sample(), initial_swap)
                if reason:
                    raise ValueError(reason)
                notify.sendall(b"WATCHDOG=1")
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"STOP prevádzkového zberu: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
