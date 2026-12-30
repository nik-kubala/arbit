"""Host monitor → schema surebet-host-status/1 (docs/remote-server-deployment.md).

Systemd cgroup CPU/RAM per unit + host (meminfo, loadavg, statvfs) + alerts.
Spustenie: python -m surebet.server.monitor --out FILE --history FILE [--interval 15]
Beží na Linuxe s systemd; na macOS (bez /proc a systemctl) píše host bez jednotiek.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

from .http_status import collect_http_sources
from .memory_monitor import (GUARD_UNIT, compute_growth as _sustained_growth,
                             guard_info, read_guard_journal)
from .ram_history import (DurableRamHistory, READER_ROLES, RESERVE_BASELINE_MB,
                          RESERVE_WARN_HEADROOM_MB, compute_reserve, read_reader_memory)

SCHEMA = "surebet-host-status/1"
HISTORY_MAX_BYTES = 256 * 1024
HISTORY_MAX_SAMPLES = 200
DISK_FREE_ALERT_MB = 1024.0
MEM_ALERT_RATIO = 0.90
PROCESS_SCAN_SEC = 60.0        # smaps_rollup najviac raz za minútu
PROCESS_MAX_PER_UNIT = 40
PROCESS_MAX_ROWS = 240
PROCESS_WALK_MAX = 4000        # jeden spoločný prechod /proc; stropy nad ním sú len pre náhľad
GROWTH_MAX_GAP_SEC = 120.0     # väčšia medzera = žiadny growth (nie prerušenie, nie leak)
GROWTH_MIN_SEC = 5.0
MEMORY_GUARD_UNIT = "surebet-server-collection-guard.service"
MEMORY_APPROVAL_PATH = "/run/surebet-server/live-approved"
MEMORY_JOURNAL_CHECK_SEC = 300.0   # žurnál guardu sa pýta najviac raz za 5 minút — monitor je unprivileged, nečitateľný žurnál ostáva unknown
MEMORY_STATUS_SAMPLES = 80        # riadky memory.samples v statusovom súbore (~20 min pri 15 s); plná história ostáva v history.json

_SYSTEMCTL_PROPS = ("MemoryCurrent", "MemoryPeak", "MemoryMax", "CPUUsageNSec",
                    "NRestarts", "LoadState", "ActiveState", "SubState", "MainPID", "ControlGroup",
                    "ActiveEnterTimestamp", "TasksCurrent")


def read_meminfo(path: str = "/proc/meminfo") -> dict[str, int]:
    """KiB → MiB. Chýbajúce alebo neplatné MemAvailable ostáva neznáme."""
    out: dict[str, int] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    available = []
    for line in lines:
        parts = line.split()
        if parts and parts[0] == "MemAvailable:":
            available.append(parts)
        elif len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "SwapTotal", "SwapFree"):
            try:
                out[parts[0].rstrip(":")] = int(parts[1])
            except ValueError:
                pass
    # Compare before rounding: an impossible value may round down to MemTotal.
    if len(available) == 1:
        parts = available[0]
        if len(parts) == 3 and parts[2] == "kB" and re.fullmatch(r"[0-9]{1,17}", parts[1]):
            kb = int(parts[1])
            if "MemTotal" not in out or kb <= out["MemTotal"]:
                out["MemAvailable"] = kb
    return {key: kb // 1024 for key, kb in out.items()}


def _available_mb(meminfo: dict[str, int]) -> float | None:
    value = meminfo.get("MemAvailable")
    total = meminfo.get("MemTotal")
    # Bound byte counts before conversion to float, including synthetic inputs.
    if type(value) not in (int, float) or not 0 <= value <= (2**64 - 1) // 1048576:
        return None
    if total is not None and (type(total) not in (int, float) or not value <= total):
        return None
    return round(float(value), 1)


def read_loadavg(path: str = "/proc/loadavg") -> list[float]:
    try:
        vals = Path(path).read_text(encoding="utf-8").split()[:3]
        return [float(v) for v in vals]
    except (OSError, ValueError):
        return [0.0, 0.0, 0.0]


def _read_lines(path: Path) -> list[str] | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def read_psi(proc_root: str = "/proc") -> dict[str, Any]:
    """PSI avg10 some/full v %; chýbajúce = None (nikdy nie vymyslená nula)."""
    out: dict[str, Any] = {}
    for resource in ("cpu", "memory"):
        vals: dict[str, float] = {}
        for line in _read_lines(Path(proc_root) / "pressure" / resource) or []:
            parts = line.split()
            if len(parts) >= 2 and parts[0] in ("some", "full"):
                for tok in parts[1:]:
                    if tok.startswith("avg10="):
                        try:
                            v = float(tok[6:])
                        except ValueError:
                            continue
                        if math.isfinite(v) and v >= 0:
                            vals[parts[0]] = round(v, 2)
        out[resource] = {"some": vals.get("some"), "full": vals.get("full")} if vals else None
    return out


def read_vmstat(proc_root: str = "/proc") -> tuple[int | None, int | None]:
    """(pswpin, pswpout) kumulatívne stránky od bootu; chýbajúce = None."""
    found: dict[str, int] = {}
    for line in _read_lines(Path(proc_root) / "vmstat") or []:
        parts = line.split()
        if len(parts) == 2 and parts[0] in ("pswpin", "pswpout"):
            try:
                v = int(parts[1])
            except ValueError:
                continue
            if v >= 0:
                found[parts[0]] = v
    return found.get("pswpin"), found.get("pswpout")


_UNIT_SAFE = re.compile(r"[A-Za-z0-9_.@-]+\Z")
_MEMORY_EVENT_KEYS = ("low", "high", "max", "oom", "oom_kill", "oom_group_kill")


def _cg_rel(control_group: Any, unit: str) -> str | None:
    """Relatívna cgroup cesta z ControlGroup; neplatná = fallback system.slice/<unit>."""
    if isinstance(control_group, str) and control_group.strip():
        rel = control_group.strip().strip("/")
        if rel and all(seg not in ("", ".", "..") for seg in rel.split("/")):
            return rel
    if unit and _UNIT_SAFE.match(unit):
        return f"system.slice/{unit}"
    return None


def _cgroup_dir(proc_root: str, rel: str) -> Path | None:
    base = Path("/sys/fs/cgroup") if proc_root == "/proc" else Path(proc_root).parent / "sys/fs/cgroup"
    try:
        cand = (base / rel).resolve()
        if cand.is_relative_to(base.resolve()):
            return cand
    except (OSError, RuntimeError):
        return None
    return None


def read_memory_events(proc_root: str, unit: str, control_group: Any = None) -> dict[str, int] | None:
    """memory.events danej jednotky; nečitateľné/chýbajúce = None."""
    rel = _cg_rel(control_group, unit)
    d = _cgroup_dir(proc_root, rel) if rel else None
    if d is None:
        return None
    out: dict[str, int] = {}
    for line in _read_lines(d / "memory.events") or []:
        parts = line.split()
        if len(parts) == 2 and parts[0] in _MEMORY_EVENT_KEYS:
            try:
                v = int(parts[1])
            except ValueError:
                continue
            if v >= 0:
                out[parts[0]] = v
    return out or None


def read_memory_stat_anon(proc_root: str, unit: str, control_group: Any = None) -> float | None:
    """cgroup memory.stat `anon` v MB pre jednotku; nečitateľné/chýbajúce = None.
    Lacné čítanie jedného súboru – vhodné pre 15 s cadenciu bez systemctl."""
    rel = _cg_rel(control_group, unit)
    d = _cgroup_dir(proc_root, rel) if rel else None
    if d is None:
        return None
    for line in _read_lines(d / "memory.stat") or []:
        parts = line.split()
        if len(parts) == 2 and parts[0] == "anon":
            try:
                v = int(parts[1])
            except ValueError:
                return None
            if v >= 0:
                return round(v / 1048576.0, 1)
            return None
    return None


class _PendingProcess(NamedTuple):
    pid: int
    identity: os.stat_result
    paths: list[str]
    matches: list[str]
    name: str
    rollup: dict[str, float | None]
    denied: bool
    status: tuple[float | None, int] | None


def _process_rollup(directory: Path) -> tuple[dict[str, float | None], bool]:
    """Keep KiB precision and distinguish a duplicate Rss from an absent one."""
    try:
        lines = (directory / "smaps_rollup").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {}, isinstance(exc, PermissionError)
    values: dict[str, float | None] = {}
    for line in lines:
        if match := re.fullmatch(r"(Rss|Pss):\s+([0-9]{1,16}) kB", line):
            field = match[1]
            values[field] = int(match[2]) / 1024 if field not in values else None
    return values, False


def _process_status(directory: Path, rollup: dict[str, float | None]) -> tuple[float | None, int]:
    threads = 1  # a verified PID accounts for at least one task
    vm_rss = []
    for line in _read_lines(directory / "status") or ():
        if match := re.fullmatch(r"Threads:\s+([1-9][0-9]{0,9})", line):
            threads = int(match[1])
        elif match := re.fullmatch(r"VmRSS:\s+([0-9]{1,16}) kB", line):
            vm_rss.append(int(match[1]) / 1024)
    return rollup.get("Rss", vm_rss[0] if len(vm_rss) == 1 else None), threads


def _comm(path: Path) -> str:
    lines = _read_lines(path)
    name = lines[0].strip()[:64] if lines else ""
    return name or "unknown"


def _cgroup_paths(proc_root: Path, pid: int) -> list[str] | None:
    directory = proc_root / str(pid)
    lines = _read_lines(directory / "cgroup")
    if lines is None:
        # A PID can exit between enumeration and lookup. Only a confirmed
        # disappearance is safe to omit without losing coverage.
        try:
            directory.stat()
        except FileNotFoundError:
            return []
        except OSError:
            pass
        return None
    unified = [line[3:].rstrip("/") or "/" for line in lines if line.startswith("0::/")]
    if unified:
        return unified if len(unified) == 1 else None
    paths = [fields[2].rstrip("/") or "/" for line in lines
             if len(fields := line.split(":", 2)) == 3 and fields[2].startswith("/")]
    return paths or None


def _proc_pids(root: Path) -> tuple[set[int], bool]:
    pids = set()
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if re.fullmatch(r"[1-9][0-9]{0,9}", entry.name):
                    if len(pids) >= PROCESS_WALK_MAX or entry.is_symlink():
                        return pids, False
                    pids.add(int(entry.name))
    except OSError:
        return pids, False
    return pids, True


def _task_count(group: Path | None) -> int | None:
    # pids.current, like TasksCurrent, includes threads and all subgroups.
    # Sample it beside the PID scan: Chromium may have shed tasks since systemctl.
    lines = _read_lines(group / "pids.current") if group else None
    if lines and len(lines) == 1 and re.fullmatch(r"[0-9]{1,10}", lines[0]):
        return int(lines[0])
    return None


def _check_direct(group: Path | None, root: Path, members: set[int]) -> bool:
    """Check for missing direct members without descending into delegated cgroups."""
    if group is None:
        return True
    try:
        with (group / "cgroup.procs").open(encoding="ascii", errors="replace") as stream:
            for index, line in enumerate(stream):
                if index >= PROCESS_WALK_MAX or not re.fullmatch(r"[1-9][0-9]{0,9}\n?", line):
                    return False
                pid = int(line)
                if pid not in members and _cgroup_paths(root, pid) != []:
                    return False
    except OSError:
        pass  # the primary source is /proc
    return True


def scan_processes(proc_root: str, units: list[str], now: float,
                   control_groups: dict[str, Any] | None = None, *,
                   task_counts: dict[str, int | None] | None = None,
                   main_pids: dict[str, int | None] | None = None,
                   totals: dict[str, dict] | None = None) -> tuple[list[dict[str, Any]], float | None, bool]:
    """One bounded /proc snapshot. Only the diagnostic PID preview is clipped.

    The most specific systemd cgroup owns the PID, including reparented children.
    Ancestors count its threads for coverage, never its memory a second time.
    """
    root = Path(proc_root)
    if not root.is_dir():
        return [], None, False
    groups = {u: _cg_rel((control_groups or {}).get(u), u) for u in sorted(set(units))}
    targets = {u: "/" + rel for u, rel in groups.items() if rel}
    directories = {u: _cgroup_dir(proc_root, rel) if rel else None for u, rel in groups.items()}
    # Scheduling hint only. With just the earlier TasksCurrent, delaying Threads
    # could let a new thread cover a missing descendant. This applies to ancestors too.
    early = {u for u, group in directories.items() if (task_counts or {}).get(u)
             and (group is None or not os.access(group / "pids.current", os.R_OK))}
    pending: dict[str, list[_PendingProcess]] = {u: [] for u in groups}
    by_unit: dict[str, list[dict]] = {u: [] for u in groups}
    members: dict[str, set[int]] = {u: set() for u in groups}
    tasks = dict.fromkeys(groups, 0)
    denied = dict.fromkeys(groups, 0)
    gaps = {u: set() for u in groups}
    pids, complete = _proc_pids(root) if groups else (set(), True)
    unknown_member = False

    def matching_units(paths: list[str]) -> list[str]:
        return [u for u, target in targets.items()
                if any(p == target or p.startswith(target + "/") for p in paths)]

    for pid in pids:
        directory = root / str(pid)
        paths = _cgroup_paths(root, pid)
        if paths is None:
            unknown_member = True
            continue
        matches = matching_units(paths)
        if not matches:
            continue
        owner = max(matches, key=lambda u: len(targets[u]))
        if any(u != owner and not targets[owner].startswith(targets[u] + "/") for u in matches):
            for u in matches:
                gaps[u].add("ambiguous")
            continue
        after = None
        try:
            identity = directory.stat()
            rollup, forbidden = _process_rollup(directory)
            status = None if early.isdisjoint(matches) else _process_status(directory, rollup)
            name = _comm(directory / "comm")
            after = _cgroup_paths(root, pid)
            if after == []:  # confirmed exit, not an inaccessible PID
                continue
            stable = after == paths and os.path.samestat(identity, directory.stat())
        except FileNotFoundError:
            continue
        except OSError:
            stable = False
        if not stable:
            if after is None:  # An unreadable destination could be any monitored subtree.
                unknown_member = True
            # A move leaves both trees without a verified sample of this PID.
            for u in matching_units(paths + (after or [])):
                gaps[u].add("changed")
            continue
        pending[owner].append(_PendingProcess(pid, identity, paths, matches, name, rollup, forbidden, status))

    # Finish all expensive rollups before sampling deferred Threads. Reverse path-component
    # order keeps subtrees together and accounts for descendants before their parent.
    counts = {}
    for owner in sorted(groups, key=lambda u: (groups[u] or "").split("/"), reverse=True):
        for process in pending[owner]:
            directory = root / str(process.pid)
            rss, threads = process.status or _process_status(directory, process.rollup)
            # A previously verified member lost during the delay leaves a gap.
            after = _cgroup_paths(root, process.pid)
            try:
                stable = after == process.paths and os.path.samestat(process.identity, directory.stat())
            except OSError:
                stable = False
            if not stable:
                if after is None:
                    unknown_member = True
                for u in matching_units(process.paths + (after or [])):
                    gaps[u].add("changed")
                continue
            for u in process.matches:
                members[u].add(process.pid)
                tasks[u] += threads
            denied[owner] += int(process.denied)
            by_unit[owner].append(dict(unit=owner, pid=process.pid, name=process.name,
                                       rss_mb=rss, pss_mb=process.rollup.get("Pss")))
        counts[owner] = _task_count(directories[owner])

    rows: list[dict[str, Any]] = []
    truncated = not complete
    for unit, rel in groups.items():
        group = directories[unit]
        issues = gaps[unit]
        current = counts[unit]
        if not complete or (unknown_member and current != tasks[unit]):
            issues.add("proc")
        if not rel or not _check_direct(group, root, members[unit]):
            issues.add("membership")
        earlier = (task_counts or {}).get(unit)
        # If pids.current became unreadable after deferral, only one task per
        # verified PID is certain at the earlier point, regardless of later growth.
        prior_tasks = tasks[unit] if unit in early else len(members[unit])
        if ((current is not None and current != tasks[unit])
                or (current is None and earlier and prior_tasks < earlier)):
            issues.add("tasks")
        main = (main_pids or {}).get(unit)
        if main and main not in members[unit]:
            issues.add("main_pid")
        unit_rows = by_unit[unit]
        if totals is not None and (unit_rows or issues):
            result = dict(pids=len(unit_rows), main_pid=main, gaps=sorted(issues), smaps_denied=denied[unit])
            for metric in ("rss", "pss"):
                key = metric + "_mb"
                values = [r[key] for r in unit_rows if r[key] is not None]
                result[metric + "_pids"] = len(values)
                result[key] = (round(sum(values), 3) if values and not issues
                               and len(values) == len(unit_rows) else None)
            totals[unit] = result
        unit_rows.sort(key=lambda r: (r["pss_mb"] is None, -(r["pss_mb"] or 0.0), r["pid"]))
        if issues or len(unit_rows) > PROCESS_MAX_PER_UNIT:
            truncated = True
        rows.extend(unit_rows[:PROCESS_MAX_PER_UNIT])
    if len(rows) > PROCESS_MAX_ROWS:
        truncated = True
    return rows[:PROCESS_MAX_ROWS], float(now), truncated


_BOOK_HISTORY = ("FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK")
_FIXED_STATE_FILES = (
    ("match_registry", "identity/match_registry.sqlite3"),
    ("match_registry_wave2b", "identity/match_registry.wave2b.sqlite3"),
    ("arb_history", "arb-history/arb_history.sqlite3"),
    ("collection_quality", "inspector/history/collection-quality.sqlite"),
) + tuple((b, f"inspector/history/{b}.sqlite") for b in _BOOK_HISTORY)


def _contained(base: Path, rel: str) -> Path | None:
    try:
        base_r = base.resolve()
        cand = (base_r / rel).resolve()
    except (OSError, RuntimeError):
        return None
    return cand if cand.is_relative_to(base_r) else None


def _db_size(base: Path, rel: str) -> int | None:
    main = _contained(base, rel)
    if main is None or not main.is_file():
        return None
    try:
        total = main.stat().st_size
    except OSError:
        return None
    for suffix in ("-wal", "-shm"):
        side_rel = rel + suffix
        side = _contained(base, side_rel)
        if side is None:
            if os.path.lexists(base / side_rel):   # symlink von = neznáme
                return None
            continue
        if side.is_file():
            try:
                total += side.stat().st_size
            except OSError:
                return None
    return total


def state_sizes(state_dir: str) -> list[dict[str, Any]]:
    """Pevné súbory stavu (hlavný + WAL/SHM); žiadny crawl, symlink von z state_dir = null.
    Riadok wave2b len keď súbor existuje (vedľa generického match_registry)."""
    base = Path(state_dir) if state_dir else Path("/var/lib/surebet-server")
    out: list[dict[str, Any]] = []
    for label, rel in _FIXED_STATE_FILES:
        if label == "match_registry_wave2b" and not os.path.lexists(base / rel):
            continue
        out.append({"label": label, "bytes": _db_size(base, rel)})
    return out


def _num_or_none(v: Any, ndigits: int) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) < 0:
        return None
    return round(float(v), ndigits)


def _psi_entry(v: Any) -> dict[str, Any] | None:
    if not isinstance(v, dict):
        return None
    out = {"some": _num_or_none(v.get("some"), 2), "full": _num_or_none(v.get("full"), 2)}
    return out if (out["some"] is not None or out["full"] is not None) else None


def _clean_processes(rows: Any) -> tuple[list[dict[str, Any]], bool]:
    out: list[dict[str, Any]] = []
    if not isinstance(rows, list):
        return out, False
    truncated = len(rows) > PROCESS_MAX_ROWS
    for r in rows[:PROCESS_MAX_ROWS]:
        if not isinstance(r, dict):
            continue
        pid = r.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            continue
        out.append({"unit": str(r.get("unit") or ""), "pid": pid,
                    "name": str(r.get("name") or "unknown")[:64],
                    "rss_mb": _num_or_none(r.get("rss_mb"), 1), "pss_mb": _num_or_none(r.get("pss_mb"), 1)})
    return out, truncated


def process_total(value: Any, main_pid: int | None) -> dict | None:
    """Validate a saved scan at both the history and operator boundaries."""
    if (not isinstance(value, dict) or value.get("main_pid") != main_pid
            or type(value.get("main_pid")) is not type(main_pid)
            or (main_pid is not None and _counter(main_pid) is None)):
        return None
    n = value.get("pids")
    if type(n) is not int or not 0 <= n <= PROCESS_WALK_MAX:
        return None
    gaps = value.get("gaps")
    allowed = ("ambiguous", "changed", "proc", "membership", "tasks", "main_pid")
    if not isinstance(gaps, list) or len(gaps) > len(allowed) or any(g not in allowed for g in gaps):
        return None
    result = dict(main_pid=main_pid, pids=n, gaps=gaps)
    for field in ("smaps_denied", "rss_pids", "pss_pids"):
        count = value.get(field)
        result[field] = count if type(count) is int and 0 <= count <= n else None
    for metric in ("rss", "pss"):
        mb = value.get(metric + "_mb")
        valid = (n and not gaps and result[metric + "_pids"] == n
                 and type(mb) in (float, int) and 0 <= mb < 2**53)
        result[metric + "_mb"] = mb if valid else None
    return result


def _clean_events(v: Any) -> dict[str, int] | None:
    if not isinstance(v, dict):
        return None
    out = {k: v[k] for k in _MEMORY_EVENT_KEYS
           if isinstance(v.get(k), int) and not isinstance(v.get(k), bool) and v[k] >= 0}
    return out or None


def _clean_sizes(v: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(v, list):
        return out
    for s in v:
        if not isinstance(s, dict) or not isinstance(s.get("label"), str):
            continue
        b = s.get("bytes")
        out.append({"label": s["label"][:64],
                    "bytes": b if isinstance(b, int) and not isinstance(b, bool) and b >= 0 else None})
    return out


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


def _counter(value: Any) -> int | None:
    """Nezáporná hodnota systemd; UINT64_MAX označuje nedostupný údaj."""
    return value if type(value) is int and 0 <= value < 2**64 - 1 else None


def _memory_mb(value: Any) -> float | None:
    return round(value / 1048576.0, 1) if _counter(value) is not None else None


def parse_systemctl_show(text: str) -> dict[str, Any]:
    props: dict[str, Any] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if key in ("MemoryCurrent", "MemoryPeak", "MemoryMax", "CPUUsageNSec",
                   "NRestarts", "MainPID", "TasksCurrent"):
            props[key] = _counter(int(val)) if re.fullmatch(r"[0-9]{1,20}", val) else None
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
                text = r.stdout if r.returncode == 0 else ""
            props = parse_systemctl_show(text)
            out[unit] = {} if props.get("LoadState") == "not-found" else props
        except (OSError, subprocess.SubprocessError, UnicodeError):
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
    cpu_ns = _counter(props.get("CPUUsageNSec"))
    prev_cpu_ns = _counter(prev_cpu_ns)
    cpu_pct: float | None = None    # % jedného jadra ako top a CPUQuota= (150 % = 1,5 jadra)
    if (cpu_ns is not None and prev_cpu_ns is not None and type(prev_at) in (int, float)
            and now > prev_at and cpu_ns >= prev_cpu_ns):
        cpu_pct = round((cpu_ns - prev_cpu_ns) / 1e9 / (now - prev_at) * 100.0, 1)
    since = str(props.get("ActiveEnterTimestamp") or "")   # text systemd, len na zobrazenie
    return {
        "active": str(props.get("ActiveState") or "unknown"),
        "sub": str(props.get("SubState") or ""),
        "main_pid": _counter(props.get("MainPID")),
        "since": since,
        "restarts": _counter(props.get("NRestarts")),
        "memory_mb": _memory_mb(props.get("MemoryCurrent")),
        "memory_peak_mb": _memory_mb(props.get("MemoryPeak")),
        "memory_max_mb": _memory_mb(props.get("MemoryMax")),
        "cpu_pct": cpu_pct,
        "cpu_seconds": round(cpu_ns / 1e9, 1) if cpu_ns is not None else None,
        "tasks": _counter(props.get("TasksCurrent")),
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
    extra = {k: history[k] for k in ("swap", "swap_at", "processes", "processes_at", "process_totals",
                                    "processes_truncated", "sizes", "guard_state",
                                    "guard_approved", "guard_stop_at", "guard_stop_reason",
                                    "guard_checked_at") if k in history}
    while True:
        text = json.dumps({"samples": samples, **extra})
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
                 disk: dict[str, float] | None = None,
                 psi: dict[str, Any] | None = None,
                 swap_counters: tuple[int | None, int | None] | None = None,
                 memory_events: dict[str, Any] | None = None,
                 processes: list[dict[str, Any]] | None = None,
                 processes_at: float | None = None,
                 processes_truncated: bool = False,
                 sizes: list[dict[str, Any]] | None = None,
                 state_dir: str | None = None,
                 guard: dict[str, Any] | None = None,
                 durable: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    """Čistá funkcia bez I/O okrem voliteľných čítaní; testy dodajú vstupy ručne.
    Growth = udržaný rast RSS jedného PID (nie tvrdenie o úniku pamäte)."""
    samples = history.get("samples") or []
    prev = samples[-1] if samples else None
    prev_cpu: dict[str, Any] = prev.get("cpu") if isinstance(prev, dict) else {}
    prev_at = prev.get("at") if isinstance(prev, dict) else None
    prev_restarts: dict[str, Any] = prev.get("restarts") if isinstance(prev, dict) else {}
    prev_units_mb: dict[str, Any] = prev.get("units_mb") if isinstance(prev, dict) else {}
    prev_enter: dict[str, Any] = prev.get("enter") if isinstance(prev, dict) else {}
    meminfo = meminfo if meminfo is not None else read_meminfo()
    load = load if load is not None else read_loadavg()
    disk = disk if disk is not None else statvfs_mb(disk_path)
    units: dict[str, Any] = {}
    alerts: list[str] = []
    cpu_count = os.cpu_count() or 1
    events_in = memory_events if isinstance(memory_events, dict) else {}
    for name, props in sorted(units_raw.items()):
        entry = unit_entry(props, prev_cpu.get(name) if isinstance(prev_cpu, dict) else None,
                           prev_at, now)
        units[name] = entry
        if (entry["memory_max_mb"] and entry["memory_mb"] is not None
                and entry["memory_mb"] > MEM_ALERT_RATIO * entry["memory_max_mb"]):
            alerts.append(f"{name}: pamäť {entry['memory_mb']:.0f} MB > 90 % MemoryMax {entry['memory_max_mb']:.0f} MB")
        if entry["active"] == "failed":
            alerts.append(f"{name}: jednotka failed (sub={entry['sub']})")
        prev_n = _counter(prev_restarts.get(name)) if isinstance(prev_restarts, dict) else None
        if prev_n is not None and entry["restarts"] is not None and entry["restarts"] > prev_n:
            alerts.append(f"{name}: reštartov {prev_n} → {entry['restarts']}")
        ev = _clean_events(events_in.get(name))
        if ev is not None:
            entry["memory_events"] = ev
    if disk.get("error") or disk.get("free_mb") is None:
        alerts.append(f"disk {disk_path}: stav sa nedá zistiť ({disk.get('error') or 'bez údajov'})")
    elif disk["free_mb"] < DISK_FREE_ALERT_MB:          # aj 0 MB = plný disk
        alerts.append(f"disk {disk_path}: voľných {disk['free_mb']:.0f} MB < {DISK_FREE_ALERT_MB:.0f} MB")
    # ---- memory: PSI, swap delty, procesy (throttle drží posledné), sizes, growth ----
    psi_now = psi if isinstance(psi, dict) else read_psi()
    psi_out = {"cpu": _psi_entry(psi_now.get("cpu")), "memory": _psi_entry(psi_now.get("memory"))}
    in_pages, out_pages = swap_counters if swap_counters is not None else read_vmstat()
    prev_swap = history.get("swap") if isinstance(history.get("swap"), dict) else {}
    prev_swap_at = history.get("swap_at")
    gap_swap = float(now) - float(prev_swap_at) if isinstance(prev_swap_at, (int, float)) and not isinstance(prev_swap_at, bool) else None
    interval_sec = round(gap_swap, 1) if gap_swap is not None and 0 < gap_swap <= GROWTH_MAX_GAP_SEC else None
    def _page_delta(cur: Any, old: Any) -> int | None:
        if not (isinstance(cur, int) and not isinstance(cur, bool) and cur >= 0
                and isinstance(old, int) and not isinstance(old, bool) and old >= 0):
            return None
        return cur - old if cur >= old else None      # reset/reboot = neznáme, nie zápor
    d_in = _page_delta(in_pages, prev_swap.get("in"))
    d_out = _page_delta(out_pages, prev_swap.get("out"))
    def _pages(v: Any) -> int | None:
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None
    interval_ok = interval_sec is not None and d_in is not None and d_out is not None
    swap_out_block = {
        "in_pages": _pages(in_pages),
        "out_pages": _pages(out_pages),
        "interval_in_pages": d_in if interval_ok else None,
        "interval_out_pages": d_out if interval_ok else None,
        "interval_s": interval_sec if interval_ok else None,
    }
    if isinstance(in_pages, int) and isinstance(out_pages, int):
        history["swap"] = {"in": in_pages, "out": out_pages}
        history["swap_at"] = float(now)
    fresh_rows, fresh_trunc = _clean_processes(processes)
    scanned = isinstance(processes_at, (int, float)) and not isinstance(processes_at, bool)
    if scanned:
        history["processes"] = fresh_rows
        history["processes_at"] = float(processes_at)
        history["processes_truncated"] = bool(processes_truncated or fresh_trunc)
    held_rows, held_trunc = _clean_processes(history.get("processes"))
    proc_rows = fresh_rows if scanned else held_rows
    proc_truncated = bool(fresh_trunc or processes_truncated) if scanned else bool(
        history.get("processes_truncated") or held_trunc)
    proc_at = history.get("processes_at")
    proc_at_val = float(proc_at) if isinstance(proc_at, (int, float)) and not isinstance(proc_at, bool) else None
    sizes_now = _clean_sizes(sizes) if sizes is not None else state_sizes(state_dir or disk_path)
    if sizes_now:
        history["sizes"] = sizes_now
    # Opakované zobrazenie poslednej snímky nie je nové meranie pre trend.
    rss_now = {f"{r['unit']}#{r['pid']}": r["rss_mb"] for r in proc_rows if r["rss_mb"] is not None} if scanned else None
    trend_series = [s for s in samples if isinstance(s, dict) and isinstance(s.get("rss"), dict)]
    if scanned:
        trend_series.append({"at": float(now), "rss": rss_now})
    growth = _sustained_growth(trend_series)
    avail_val = _available_mb(meminfo)
    cur_units_mb = {k: units[k]["memory_mb"] for k in sorted(units)}
    status_samples = [{"at": float(s["at"]), "available_mb": _num_or_none(s.get("available_mb"), 1),
                       "units": s.get("units_mb") or {}, "swap_in_pages": s.get("swap_in"),
                       "swap_out_pages": s.get("swap_out")}
                      for s in samples
                      if isinstance(s, dict) and isinstance(s.get("at"), (int, float))]
    status_samples.append({"at": float(now), "available_mb": avail_val, "units": cur_units_mb,
                           "swap_in_pages": _pages(in_pages), "swap_out_pages": _pages(out_pages)})
    status_samples = status_samples[-MEMORY_STATUS_SAMPLES:]
    guard_in = guard if isinstance(guard, dict) else {}
    # History can date an earlier STOP, but cannot confirm current approval.
    guard_state = str(guard_in.get("state") or "unknown")
    guard_approved = guard_in.get("approved")
    if not isinstance(guard_approved, bool):
        guard_approved = None
    guard_stop_at = guard_in.get("last_stop_at") if guard_in.get("last_stop_at") is not None else history.get("guard_stop_at")
    guard_stop_reason = guard_in.get("last_stop_reason") or history.get("guard_stop_reason")
    if isinstance(guard_stop_at, (int, float)) and not isinstance(guard_stop_at, bool):
        history["guard_stop_at"] = float(guard_stop_at)
    if guard_stop_reason:
        history["guard_stop_reason"] = str(guard_stop_reason)[:240]
    # ---- durable 14-day RAM history: preaggregated ranges + reserve/growth warnings ----
    durable_out: dict[str, Any] | None = None
    if isinstance(durable, dict):
        # Incomplete flagy sa surfajjú AJ pri available=False (prvý zápis zlyhal)
        incomplete = durable.get("incomplete")
        if isinstance(incomplete, dict) and incomplete:
            _STREAM_LABELS = {
                "host": "hostiteľské vzorky",
                "svc": "vzorky služieb",
                "rss": "RSS/PSS agregáty",
                "readers": "telemetria čitateľov",
                "rss_partial": "RSS/PSS sken (chýbajú procesy alebo merania)",
            }
            failed = [_STREAM_LABELS.get(k, k) for k, v in incomplete.items() if v]
            if failed:
                alerts.append(f"RAM história neúplná: {', '.join(failed)}")
        if durable.get("available"):
            if avail_val is None:
                durable = {**durable, "reserve": compute_reserve(None, now=now)}
            durable_out = durable
            reserve = durable.get("reserve")
            if isinstance(reserve, dict):
                r_level = reserve.get("level")
                r_headroom = reserve.get("headroom_mb")
                r_avail = reserve.get("available_mb")
                r_baseline = reserve.get("baseline_mb")
                r_trend = reserve.get("trend")
                # None-safe formátovanie – malformed reserve nesmie hodiť
                def _fmt(v: Any) -> str:
                    return f"{v:.0f}" if isinstance(v, (int, float)) and not isinstance(v, bool) else "?"
                _headroom_ok = (isinstance(r_headroom, (int, float))
                                and not isinstance(r_headroom, bool))
                # Alert len pri skutočne nízkom headroome – falling trend pri vysokom
                # headroome NESMIE vytvoriť false "Malá rezerva" (compute_reserve
                # eskaluje ok→warn pri falling aj pri vysokom headroome)
                if r_level == "critical" and _headroom_ok:
                    alerts.append(f"RAM pod prahom zastavenia zberu: rezerva {_fmt(r_headroom)} MB "
                                  f"(voľných {_fmt(r_avail)} MB < prah {_fmt(r_baseline)} MB)")
                elif (r_level == "warn" and _headroom_ok
                      and r_headroom < RESERVE_WARN_HEADROOM_MB):
                    # "Malá rezerva" len pri SKUTOČNE nízkom headroome,
                    # nie len preto že level==warn z falling eskalácie
                    alerts.append(f"Malá rezerva do zastavenia zberu: {_fmt(r_headroom)} MB "
                                  f"nad prahom {_fmt(r_baseline)} MB")
                elif (r_trend == "falling" and _headroom_ok
                      and r_headroom < RESERVE_WARN_HEADROOM_MB * 2):
                    # Falling trend hlásime len ak je headroom už relatívne nízky
                    alerts.append("Rezerva do zastavenia zberu klesá (posledná hodina)")
            for g in (durable.get("growth") or []):
                if isinstance(g, dict) and isinstance(g.get("unit"), str):
                    alerts.append(f"{g['unit']}: trvalý rast RAM "
                                  f"{g.get('from_mb', '?')} → {g.get('to_mb', '?')} MB")
    status = {
        "schema": SCHEMA,
        "at": now,
        "host": {
            "hostname": platform.node(),
            "cpu_count": cpu_count,
            "load": load,
            "mem_total_mb": meminfo.get("MemTotal", 0),
            "mem_available_mb": avail_val,
            "swap_used_mb": max(0, meminfo.get("SwapTotal", 0) - meminfo.get("SwapFree", 0)),
            "disks": [{"path": disk_path, **disk}],
        },
        "units": units,
        "memory": {
            "processes": proc_rows,
            "processes_truncated": proc_truncated,
            "processes_at": proc_at_val,
            "growth": growth,
            "psi": psi_out,
            "samples": status_samples,
            "available_mb": avail_val,
            "swap": swap_out_block,
            "guard": {"state": guard_state, "approved": guard_approved,
                      "last_stop_at": guard_stop_at, "last_stop_reason": guard_stop_reason},
            "events": {k: units[k].get("memory_events") for k in units
                       if "memory_events" in units[k]},
            "sizes": sizes_now,
            "durable": durable_out,
        },
        "alerts": alerts,
    }
    sample = {"at": now, "available_mb": avail_val,
              "units_mb": {k: units[k]["memory_mb"] for k in sorted(units)},
              "rss": rss_now, "swap_in": _pages(in_pages), "swap_out": _pages(out_pages),
              "enter": {k: str(units_raw.get(k, {}).get("ActiveEnterTimestamp") or "") for k in units},
              "cpu": {k: _counter(v.get("CPUUsageNSec")) for k, v in units_raw.items()},
              "restarts": {k: units[k]["restarts"] for k in units}}
    history.setdefault("samples", []).append(sample)
    return status, alerts


def collect_once(now: float, out_path: str, history_path: str, unit_prefix: str = "surebet-server-",
                 units: list[str] | None = None, disk_path: str = "/var/lib/surebet-server",
                 runner: Callable[[list[str]], str] | None = None,
                 proc_root: str = "/proc", state_dir: str | None = None,
                 approval_path: str = MEMORY_APPROVAL_PATH,
                 journal_runner: Callable[[list[str]], str] | None = None,
                 ram_history: DurableRamHistory | None = None, *,
                 http_clock: Callable[[], float] | None = None) -> dict[str, Any]:
    history = load_history(history_path)
    names = units if units is not None else (list_units(unit_prefix, runner) or
                                             [unit_prefix + n for n in
                                              ("gateway.service", "scanner.service", "inspector.service")])
    raw = query_units(names, runner)
    last_at = history.get("processes_at")
    due = not (isinstance(last_at, (int, float)) and not isinstance(last_at, bool)
               and 0 <= float(now) - float(last_at) < PROCESS_SCAN_SEC)
    fresh: list[dict[str, Any]] = []
    fresh_at: float | None = None
    fresh_trunc = False
    totals = history.get("process_totals")
    main_pids = {unit: props.get("MainPID") for unit, props in raw.items()}
    if due:
        totals = {}
        cgroups = {u: (raw.get(u) or {}).get("ControlGroup") for u in names}
        tasks = {unit: props.get("TasksCurrent") for unit, props in raw.items()}
        services = [name for name in names if name.endswith(".service")]
        fresh, fresh_at, fresh_trunc = scan_processes(proc_root, services, float(now), cgroups,
                                                     task_counts=tasks, main_pids=main_pids, totals=totals)
        if fresh_at is None:
            for key in ("processes_at", "processes", "processes_truncated"):
                history.pop(key, None)
    if isinstance(totals, dict):
        # A restart during the 60 s hold invalidates the old totals immediately.
        if not due:
            totals = {u: row for u, pid in main_pids.items()
                      if (row := process_total(totals.get(u), pid)) is not None}
            held, _ = _clean_processes(history.get("processes"))
            history["processes"] = [row for row in held if row["unit"] in totals]
        history["process_totals"] = totals
        missing = any(u.endswith(".service") and u not in totals and (main_pids[u] or p.get("TasksCurrent"))
                      for u, p in raw.items())
        partial = missing or (fresh_at is None and due) or any(
            t["rss_mb"] is None or t["pss_mb"] is None for t in totals.values())
    else:
        partial = bool(history.get("processes_truncated"))
    events = {u: read_memory_events(proc_root, u, (raw.get(u) or {}).get("ControlGroup")) for u in names}
    checked_at = history.get("guard_checked_at")
    journal_due = not (isinstance(checked_at, (int, float)) and not isinstance(checked_at, bool)
                       and 0 <= float(now) - float(checked_at) < MEMORY_JOURNAL_CHECK_SEC)
    stop_at = history.get("guard_stop_at") if isinstance(history.get("guard_stop_at"), (int, float)) else None
    stop_reason = history.get("guard_stop_reason") if isinstance(history.get("guard_stop_reason"), str) else None
    if journal_due:
        found_at, found_reason = read_guard_journal(journal_runner)
        if found_reason:
            stop_at, stop_reason = found_at, found_reason
        history["guard_checked_at"] = float(now)
    guard = guard_info(raw, approval_path=approval_path,
                       last_stop_at=stop_at, last_stop_reason=stop_reason)
    history["guard_state"] = guard["state"]
    history["guard_approved"] = guard["approved"]
    # ---- durable RAM history: host 5s + service 15s + rss 60s + readers ----
    # Celý blok je v try/except – chyba durable nesmie zhodiť normal status.
    durable_snapshot: dict[str, Any] | None = None
    meminfo_now = read_meminfo(str(Path(proc_root) / "meminfo"))
    if ram_history is not None:
        try:
            psi_now = read_psi(proc_root)
            avail_now = _available_mb(meminfo_now)
            cpu_psi_now = _num_or_none((psi_now.get("cpu") or {}).get("some"), 2) if isinstance(psi_now.get("cpu"), dict) else None
            mem_psi_now = _num_or_none((psi_now.get("memory") or {}).get("some"), 2) if isinstance(psi_now.get("memory"), dict) else None
            # Host vzorka (5 s cadencia – lacné čítanie /proc, bez systemctl)
            ram_history.record_host(float(now), avail_now, cpu_psi_now, mem_psi_now)
            # Service vzorky (15 s – MemoryCurrent + cgroup anon + MainPID zo systemctl)
            svc_units: dict[str, tuple[float | None, float | None, int | None]] = {}
            for name in names:
                props = raw.get(name) or {}
                mem_mb = _memory_mb(props.get("MemoryCurrent"))
                anon_mb = read_memory_stat_anon(proc_root, name, props.get("ControlGroup"))
                main_pid = props.get("MainPID")
                pid_val = main_pid if isinstance(main_pid, int) and not isinstance(main_pid, bool) and main_pid > 0 else None
                svc_units[name] = (mem_mb, anon_mb, pid_val)
            ram_history.record_service(float(now), svc_units)
            # Only complete per-metric sums from the full scan, never the top PID preview.
            if fresh_at is not None:
                rss_units = {u: (t["rss_mb"], t["pss_mb"]) for u, t in totals.items()
                             if t["rss_mb"] is not None or t["pss_mb"] is not None}
                if rss_units:
                    ram_history.record_rss(float(now), rss_units)
            # reader-memory.json pre inspector/scanner – validácia voči MainPID
            effective_state_dir = state_dir or disk_path
            for role in READER_ROLES:
                unit_name = f"{unit_prefix}{role}.service"
                props = raw.get(unit_name) or {}
                main_pid = props.get("MainPID")
                active_pid = main_pid if isinstance(main_pid, int) and not isinstance(main_pid, bool) and main_pid > 0 else None
                sample = read_reader_memory(effective_state_dir, role, now=float(now),
                                            active_main_pid=active_pid)
                ram_history.record_reader(sample)
            # Zber live MainPID pre filtráciu growth (reštart = stará PID sa nehlási)
            live_pids: dict[str, int | None] = {}
            for name in names:
                props = raw.get(name) or {}
                mp = props.get("MainPID")
                live_pids[name] = mp if isinstance(mp, int) and not isinstance(mp, bool) and mp > 0 else None
            durable_snapshot = ram_history.snapshot(float(now), live_pids=live_pids)
            # Čerstvý reserve z AKTUÁLNEJ hodnoty MemAvailable – prepíše cache
            # (cache má charty/trendy 240 s, ale reserve musí byť vždy fresh)
            if durable_snapshot is not None:
                if durable_snapshot.get("available"):
                    fresh_reserve = ram_history.refresh_reserve(avail_now, now=float(now))
                    durable_snapshot = {**durable_snapshot, "reserve": fresh_reserve}
                # Preserve actual gaps between scans. Preview clipping loses no totals.
                if partial:
                    inc = dict(durable_snapshot.get("incomplete") or {})
                    inc["rss_partial"] = True
                    durable_snapshot = {**durable_snapshot, "incomplete": inc}
        except Exception:
            durable_snapshot = None   # durable zlyhanie nikdy nezhodí status
    status, _ = build_status(now, raw, history, disk_path=disk_path,
                             meminfo=meminfo_now,
                             psi=read_psi(proc_root), swap_counters=read_vmstat(proc_root),
                             memory_events=events,
                             processes=fresh if fresh_at is not None else None,
                             processes_at=fresh_at,
                             processes_truncated=fresh_trunc,
                             state_dir=state_dir or disk_path, guard=guard,
                             durable=durable_snapshot)
    if isinstance(totals, dict):
        status["memory"]["process_totals"] = totals
    # Keep host/guard/process timestamps anchored to the original sample. Explicit
    # time callers have a fixed clock; both CLI paths measure producer reads live.
    status["http_sources"], status["http_checked_at"] = collect_http_sources(
        state_dir or disk_path, raw, unit_prefix, http_clock if http_clock is not None else lambda: now)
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


def collect_host_only(now: float, proc_root: str = "/proc",
                      ram_history: DurableRamHistory | None = None) -> None:
    """Lacná host vzorka bez systemctl – len /proc/meminfo + PSI.
    Volá sa medzi full collectmi pre 5 s cadenciu durable host streamu."""
    if ram_history is None:
        return
    meminfo = read_meminfo(str(Path(proc_root) / "meminfo"))
    psi = read_psi(proc_root)
    avail = _available_mb(meminfo)
    cpu_psi = _num_or_none((psi.get("cpu") or {}).get("some"), 2) if isinstance(psi.get("cpu"), dict) else None
    mem_psi = _num_or_none((psi.get("memory") or {}).get("some"), 2) if isinstance(psi.get("memory"), dict) else None
    ram_history.record_host(float(now), avail, cpu_psi, mem_psi)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.server.monitor",
                                 description="Host monitor → surebet-host-status/1")
    ap.add_argument("--out", required=True, help="výstupný JSON (číta ho Inspector --host-status)")
    ap.add_argument("--history", required=True, help="ohraničený hist. súbor pre cpu_pct/restarty")
    ap.add_argument("--interval", type=float, default=15.0, help="sekundy medzi full zápismi (0 = raz)")
    ap.add_argument("--host-interval", type=float, default=5.0,
                    help="sekundy medzi lacnými host vzorkami do durable histórie (0 = vypnuté)")
    ap.add_argument("--unit-prefix", default="surebet-server-")
    ap.add_argument("--disk-path", default="/var/lib/surebet-server")
    ap.add_argument("--proc-root", default="/proc")
    ap.add_argument("--ram-history-dir", default=None,
                    help="adresár trvalej 14-dňovej RAM histórie (predvolene <history parent>/ram-history)")
    a = ap.parse_args(argv)
    interval = max(0.0, a.interval)
    host_interval = max(0.0, a.host_interval)
    ram_dir = a.ram_history_dir or str(Path(a.history).resolve().parent / "ram-history")
    ram_hist = DurableRamHistory(ram_dir)
    if interval <= 0:
        # One-shot režim: jediný full collect, žiadny loop
        collect_once(time.time(), a.out, a.history, a.unit_prefix, disk_path=a.disk_path,
                     proc_root=a.proc_root, ram_history=ram_hist, http_clock=time.time)
        return 0
    # Multi-cadencia loop: tick na min(interval, host_interval)
    tick = min(interval, host_interval) if host_interval > 0 else interval
    last_full = 0.0
    while True:
        now = time.time()
        full_due = now - last_full >= interval
        # Lacná host vzorka LEN keď full collect NIE JE due – inak duplicit
        # (collect_once už host zaznamená v rámci full collectu)
        if host_interval > 0 and not full_due:
            collect_host_only(now, proc_root=a.proc_root, ram_history=ram_hist)
        if full_due:
            collect_once(now, a.out, a.history, a.unit_prefix, disk_path=a.disk_path,
                         proc_root=a.proc_root, ram_history=ram_hist, http_clock=time.time)
            last_full = now
        time.sleep(tick)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
