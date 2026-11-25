"""Host monitor → schema surebet-host-status/1 (docs/remote-server-deployment.md).

Systemd cgroup CPU/RAM per unit + host (meminfo, loadavg, statvfs) + alerts.
Spustenie: python -m surebet.server.monitor --out FILE --history FILE [--interval 15]
Beží na Linuxe s systemd; na macOS (bez /proc a systemctl) píše host bez jednotiek.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

SCHEMA = "surebet-host-status/1"
HISTORY_MAX_BYTES = 256 * 1024
HISTORY_MAX_SAMPLES = 200
DISK_FREE_ALERT_MB = 1024.0
MEM_ALERT_RATIO = 0.90

_SYSTEMCTL_PROPS = ("MemoryCurrent", "MemoryPeak", "MemoryMax", "CPUUsageNSec",
                    "NRestarts", "ActiveState", "SubState", "MainPID",
                    "ActiveEnterTimestamp", "TasksCurrent")


def read_meminfo(path: str = "/proc/meminfo") -> dict[str, int]:
    """KB → MB. Chýbajúci /proc (macOS) = nulový host, nie pád."""
    out: dict[str, int] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            try:
                out[parts[0].rstrip(":")] = int(parts[1]) // 1024
            except ValueError:
                pass
    return out


def read_loadavg(path: str = "/proc/loadavg") -> list[float]:
    try:
        vals = Path(path).read_text(encoding="utf-8").split()[:3]
        return [float(v) for v in vals]
    except (OSError, ValueError):
        return [0.0, 0.0, 0.0]


def statvfs_mb(path: str) -> dict[str, Any]:
    try:
        u = os.statvfs(path)
    except OSError as e:        # nečitateľný disk nie je „0 MB voľných“ ani „v poriadku“
        return {"total_mb": None, "free_mb": None, "used_pct": None, "error": f"{type(e).__name__}: {e}"}
    total = u.f_blocks * u.f_frsize / 1048576.0
    free = u.f_bavail * u.f_frsize / 1048576.0
    used = total - free
    return {"total_mb": round(total, 1), "free_mb": round(free, 1),
            "used_pct": round(used / total * 100.0, 1) if total else 0.0}


def parse_systemctl_show(text: str) -> dict[str, Any]:
    props: dict[str, Any] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if key in ("MemoryCurrent", "MemoryPeak", "MemoryMax", "CPUUsageNSec",
                   "NRestarts", "MainPID", "TasksCurrent"):
            props[key] = int(val) if val.lstrip("-").isdigit() else None
        elif key == "ActiveEnterTimestamp":
            props[key] = val
        else:
            props[key] = val
    return props


def query_units(units: list[str], runner: Callable[[list[str]], str] | None = None) -> dict[str, dict[str, Any]]:
    """Fake runner v testoch vracia pevný výstup; bez runnera = skutočný systemctl."""
    out: dict[str, dict[str, Any]] = {}
    if not units:
        return out
    for unit in units:
        try:
            if runner is not None:
                text = runner(["systemctl", "show", unit, "--property=" + ",".join(_SYSTEMCTL_PROPS)])
            else:
                r = subprocess.run(["systemctl", "show", unit,
                                    "--property=" + ",".join(_SYSTEMCTL_PROPS)],
                                   capture_output=True, text=True, timeout=10)
                text = r.stdout
            out[unit] = parse_systemctl_show(text)
        except (OSError, subprocess.SubprocessError):
            out[unit] = {}
    return out


def list_units(prefix: str, runner: Callable[[list[str]], str] | None = None) -> list[str]:
    if runner is not None:
        return runner(["list-units", prefix])  # type: ignore[return-value]
    try:
        r = subprocess.run(["systemctl", "list-units", f"{prefix}*", "--no-legend", "--plain"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    names = [line.split()[0] for line in r.stdout.splitlines() if line.split()]
    return sorted(n for n in names if n.startswith(prefix))


def unit_entry(props: dict[str, Any], prev_cpu_ns: int | None, prev_at: float | None,
               now: float) -> dict[str, Any]:
    mem = props.get("MemoryCurrent")
    mem_mb = round(mem / 1048576.0, 1) if isinstance(mem, int) and mem >= 0 else 0.0
    peak = props.get("MemoryPeak")
    peak_mb = round(peak / 1048576.0, 1) if isinstance(peak, int) and peak > 0 else None
    mx = props.get("MemoryMax")
    max_mb = round(mx / 1048576.0, 1) if isinstance(mx, int) and mx > 0 else None
    cpu_ns = props.get("CPUUsageNSec")
    cpu_sec = round(cpu_ns / 1e9, 1) if isinstance(cpu_ns, int) and cpu_ns >= 0 else 0.0
    cpu_pct: float | None = None    # % jedného jadra ako top a CPUQuota= (150 % = 1,5 jadra)
    if (isinstance(cpu_ns, int) and isinstance(prev_cpu_ns, int) and prev_at is not None
            and now > prev_at and cpu_ns >= prev_cpu_ns):
        cpu_pct = round((cpu_ns - prev_cpu_ns) / 1e9 / (now - prev_at) * 100.0, 1)
    since = str(props.get("ActiveEnterTimestamp") or "")   # text systemd, len na zobrazenie
    pid = props.get("MainPID")
    tasks = props.get("TasksCurrent")
    return {
        "active": str(props.get("ActiveState") or "inactive"),
        "sub": str(props.get("SubState") or ""),
        "main_pid": pid if isinstance(pid, int) else 0,
        "since": since,
        "restarts": props.get("NRestarts") if isinstance(props.get("NRestarts"), int) else 0,
        "memory_mb": mem_mb,
        "memory_peak_mb": peak_mb,
        "memory_max_mb": max_mb,
        "cpu_pct": cpu_pct,
        "cpu_seconds": cpu_sec,
        "tasks": tasks if isinstance(tasks, int) else 0,
    }


def load_history(path: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"samples": []}
    except (OSError, ValueError):
        return {"samples": []}


def save_history(path: str, history: dict[str, Any]) -> None:
    samples = history.get("samples") or []
    while len(samples) > HISTORY_MAX_SAMPLES:
        samples.pop(0)
    while True:
        text = json.dumps({"samples": samples})
        if len(text.encode()) <= HISTORY_MAX_BYTES or not samples:
            break
        samples.pop(0)
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def build_status(now: float, units_raw: dict[str, dict[str, Any]],
                 history: dict[str, Any], disk_path: str = "/var/lib/surebet-server",
                 meminfo: dict[str, int] | None = None,
                 load: list[float] | None = None,
                 disk: dict[str, float] | None = None) -> tuple[dict[str, Any], list[str]]:
    """Čistá funkcia bez I/O — testy dodajú meminfo/load/disk/units ručne."""
    samples = history.get("samples") or []
    prev = samples[-1] if samples else None
    prev_cpu: dict[str, Any] = prev.get("cpu") if isinstance(prev, dict) else {}
    prev_at = prev.get("at") if isinstance(prev, dict) else None
    prev_restarts: dict[str, Any] = prev.get("restarts") if isinstance(prev, dict) else {}
    meminfo = meminfo if meminfo is not None else read_meminfo()
    load = load if load is not None else read_loadavg()
    disk = disk if disk is not None else statvfs_mb(disk_path)
    units: dict[str, Any] = {}
    alerts: list[str] = []
    cpu_count = os.cpu_count() or 1
    for name, props in sorted(units_raw.items()):
        entry = unit_entry(props, prev_cpu.get(name) if isinstance(prev_cpu, dict) else None,
                           prev_at, now)
        units[name] = entry
        if entry["memory_max_mb"] and entry["memory_mb"] > MEM_ALERT_RATIO * entry["memory_max_mb"]:
            alerts.append(f"{name}: pamäť {entry['memory_mb']:.0f} MB > 90 % MemoryMax {entry['memory_max_mb']:.0f} MB")
        if entry["active"] == "failed":
            alerts.append(f"{name}: jednotka failed (sub={entry['sub']})")
        prev_n = prev_restarts.get(name) if isinstance(prev_restarts, dict) else None
        if isinstance(prev_n, int) and entry["restarts"] > prev_n:
            alerts.append(f"{name}: reštartov {prev_n} → {entry['restarts']}")
    if disk.get("error") or disk.get("free_mb") is None:
        alerts.append(f"disk {disk_path}: stav sa nedá zistiť ({disk.get('error') or 'bez údajov'})")
    elif disk["free_mb"] < DISK_FREE_ALERT_MB:          # aj 0 MB = plný disk
        alerts.append(f"disk {disk_path}: voľných {disk['free_mb']:.0f} MB < {DISK_FREE_ALERT_MB:.0f} MB")
    status = {
        "schema": SCHEMA,
        "at": now,
        "host": {
            "hostname": platform.node(),
            "cpu_count": cpu_count,
            "load": load,
            "mem_total_mb": meminfo.get("MemTotal", 0),
            "mem_available_mb": meminfo.get("MemAvailable", 0),
            "swap_used_mb": max(0, meminfo.get("SwapTotal", 0) - meminfo.get("SwapFree", 0)),
            "disks": [{"path": disk_path, **disk}],
        },
        "units": units,
        "alerts": alerts,
    }
    sample = {"at": now,
              "cpu": {k: (v.get("CPUUsageNSec") if isinstance(v, dict) else None) for k, v in units_raw.items()},
              "restarts": {k: units[k]["restarts"] for k in units}}
    history.setdefault("samples", []).append(sample)
    return status, alerts


def collect_once(now: float, out_path: str, history_path: str, unit_prefix: str = "surebet-server-",
                 units: list[str] | None = None, disk_path: str = "/var/lib/surebet-server",
                 runner: Callable[[list[str]], str] | None = None) -> dict[str, Any]:
    history = load_history(history_path)
    names = units if units is not None else (list_units(unit_prefix, runner) or
                                             [unit_prefix + n for n in
                                              ("gateway.service", "scanner.service", "inspector.service")])
    raw = query_units(names, runner)
    status, _ = build_status(now, raw, history, disk_path=disk_path)
    save_history(history_path, history)
    p = Path(out_path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(status), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass
    return status


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.server.monitor",
                                 description="Host monitor → surebet-host-status/1")
    ap.add_argument("--out", required=True, help="výstupný JSON (číta ho Inspector --host-status)")
    ap.add_argument("--history", required=True, help="ohraničený hist. súbor pre cpu_pct/restarty")
    ap.add_argument("--interval", type=float, default=15.0, help="sekundy medzi zápismi (0 = raz)")
    ap.add_argument("--unit-prefix", default="surebet-server-")
    ap.add_argument("--disk-path", default="/var/lib/surebet-server")
    a = ap.parse_args(argv)
    interval = max(0.0, a.interval)
    while True:
        collect_once(time.time(), a.out, a.history, a.unit_prefix, disk_path=a.disk_path)
        if interval <= 0:
            break
        time.sleep(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
