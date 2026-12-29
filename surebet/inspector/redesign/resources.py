"""Operator-only host diagnostics. One producer publishes immutable snapshots for all viewers."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import deque
from contextlib import suppress
from heapq import nsmallest
from pathlib import Path

from ...ingestion.registry import infos
from ...server.http_status import HTTP_FRESH_SEC, http_window
from ...server.monitor import PROCESS_SCAN_SEC, process_total
from ...server.ram_history import RESERVE_BASELINE_MB
from ..ops import HOST_SCHEMA, MAX_STATUS_BYTES
from ..quality_resources import ResourceSampler
from .resource_backup import BackupMonitor
from .resource_files import (directory_fd, host_history, mapping, number,
                             profile_summary, read_json)

_FRESH = 45
_UNIT = re.compile(r"surebet-server-([a-z][a-z0-9-]{0,47}(?:@[a-z][a-z0-9-]{0,31})?)\.service")
_PRIVATE = re.compile(r"cookie|secret|passwd|password|token|key-?id|api-?key|proxy|balance|chat-?id|bearer|\d{6}|[a-f0-9]{16}")
_METRICS = ("cpu_pct", "available_mb", "total_mb", "headroom_mb", "disk_free_mb",
            "disk_total_mb", "read_bps", "write_bps", "rx_bps", "tx_bps")
_EMPTY = dict.fromkeys(_METRICS)


def _status(path):
    if path:
        with suppress(OSError, ValueError, RecursionError), directory_fd(path.parent) as fd:
            doc = read_json(fd, path.name, MAX_STATUS_BYTES)
            if doc.get("schema") == HOST_SCHEMA:
                return doc
    return {}


def _commit(proc, unit, pid):
    """As in surebetctl, trust only an immutable release pinned to the running unit.

    Never infer a running version from the mutable `current` link or the interpreter.
    """
    if type(pid) is not int or not 0 < pid < 2**31:
        return None
    base = proc / str(pid)
    with suppress(OSError, ValueError):
        with (base / "cgroup").open("rb") as f:
            group = f.read(4096)
        paths = {f"0::/system.slice/{unit}".encode()}
        if "@" in unit:
            template = unit.partition("@")[0].replace("-", r"\x2d")
            paths.add(f"0::/system.slice/system-{template}.slice/{unit}".encode())
        if paths.isdisjoint(group.splitlines()):
            return None
        # Select only a pinned PYTHONPATH. Never retain or log process data.
        with (base / "environ").open("rb") as f:
            matches = re.findall(rb"(?:^|\0)PYTHONPATH=/opt/surebet-server/releases/([A-Za-z0-9_-]{1,96})(?=\0)",
                                 f.read(65536))
        if len(matches) != 1:
            return None
        revision = base / "root/opt/surebet-server/releases" / matches[0].decode("ascii") / "REVISION"
        with revision.open("rb") as f:
            sha = f.read(64).strip()
        if re.fullmatch(b"[a-f0-9]{8,40}", sha) and (base / "cgroup").read_bytes() == group:
            return sha.decode("ascii")
    return None


def _unit_state(value):
    return value if value in ("active", "inactive", "failed", "activating") else "unknown"


def _service_candidates(status):
    for unit, raw in mapping(status.get("units")).items():
        match = _UNIT.fullmatch(unit)
        if not match or _PRIVATE.search(match[1]) or not isinstance(raw, dict):
            continue
        active = _unit_state(raw.get("active"))
        mb = number(raw.get("memory_mb"))
        priority = (active != "failed", active != "unknown", -(mb or 0))
        yield priority, unit, raw.get("main_pid"), dict(
            name=match[1], active=active, memory_mb=mb,
            cpu_pct=number(raw.get("cpu_pct")), restarts=number(raw.get("restarts")))


def _process_totals(status):
    """Validate coverage separately for RSS and PSS. Never expose process identities."""
    memory = mapping(status.get("memory"))
    if "process_totals" not in memory:
        return {}, _pss_state(memory)  # legacy monitor
    totals = mapping(memory.get("process_totals"))
    result = {}
    measured = partial = False
    for unit, raw in mapping(status.get("units")).items():
        if not _UNIT.fullmatch(unit) or not isinstance(raw, dict):
            continue
        t = process_total(totals.get(unit), raw.get("main_pid"))
        if not t or not t["pids"]:
            partial |= unit in totals or bool(raw.get("main_pid") or raw.get("tasks"))
            continue
        row = {k: t[k] for k in ("pids", "rss_pids", "pss_pids", "rss_mb", "pss_mb")}
        measured |= bool(row["pss_pids"])
        partial |= row["pss_mb"] is None
        result[unit] = row
    return result, "unavailable" if not measured else "partial" if partial else "available"


def _services(status, proc, totals):
    rows, commits = [], set()
    # Prioritize failures before both the lookup bound and the UI's six-row preview.
    for _, unit, pid, row in nsmallest(96, _service_candidates(status), key=lambda item: item[0]):
        sha = _commit(proc, unit, pid) if row["active"] == "active" else None
        if sha:
            commits.add(sha)
        row["commit"] = sha[:12] if sha else None
        row.update(totals.get(unit, {}))
        rows.append(row)
    if sum(bool(r["commit"]) for r in rows) < 2:
        return rows, None
    if len(commits) == 1:
        return rows, False
    # Different abbreviations of a single revision do not prove drift.
    longest = max(commits, key=len)
    return rows, None if all(longest.startswith(sha) for sha in commits) else True


def _guard(memory, at):
    # The journal reason can contain arbitrary exception text. A past STOP is not current state.
    guard = mapping(memory.get("guard"))
    approved = guard.get("approved")
    stop = number(guard.get("last_stop_at"), at)
    return dict(state=_unit_state(guard.get("state")),
                approved=approved if isinstance(approved, bool) else None, last_stop_at=stop or None)


def _pss_state(memory):
    rows = memory.get("processes")
    if not isinstance(rows, list):
        return "unavailable"
    measured = sum(number(mapping(row).get("pss_mb")) is not None for row in rows)
    if not measured:
        return "unavailable"
    incomplete = mapping(mapping(memory.get("durable")).get("incomplete"))
    if measured < len(rows) or memory.get("processes_truncated") is not False or incomplete.get("rss_partial"):
        return "partial"
    return "available"


_NO_HTTP = dict(at=None, since=None, responses=None, http_403=None, http_429=None)


def _http_sources(doc, now):
    # Older monitors used the host timestamp as their HTTP cutoff.
    checked = number(doc.get("http_checked_at", doc["at"]), now)
    samples = mapping(doc.get("http_sources")) if checked and checked >= doc["at"] else {}
    return [dict(key=key, name=info.bookmaker, mode=info.collector_mode,
                 **(http_window(samples.get(key), checked) or _NO_HTTP))
            for key, info in infos().items() if info.prematch]


def _disk(proc, directory):
    """Match just the state filesystem device; summing all devices double-counts partitions."""
    with suppress(OSError, ValueError, AttributeError):
        dev = directory.stat().st_dev
        key = [str(os.major(dev)), str(os.minor(dev))]
        with (proc / "diskstats").open() as f:
            for line in f:
                fields = line.split()
                if len(fields) >= 10 and fields[:2] == key:
                    return dev, int(fields[5]) * 512, int(fields[9]) * 512
    return None


def _ram_ranges(memory, now):
    durable = mapping(memory.get("durable"))
    ranges = mapping(durable.get("ranges"))
    result = {}
    for key in ("1h", "6h", "24h"):
        points = ranges.get(key)
        if isinstance(points, list):
            result[key] = [dict(at=at, available_mb=mb) for p in points[:24]
                           if (at := number(mapping(p).get("at"))) and now - 86400 <= at <= now
                           and (mb := number(p.get("available_mb"))) is not None]
    return result, mapping(durable.get("incomplete")).get("host") is True


def _series_for_wire(series, now):
    """Keep the last measured point in each 1, 3 or 10 minute bucket (≤271 points)."""
    buckets = {}
    minute = now // 60 * 60
    for point in series:
        at = point["at"]
        if now - 86400 <= at <= now:
            # _record already coalesces by wall-clock minute. A moving, age-based
            # grid can merge adjacent minutes and manufacture a gap at every drift.
            step = 60 if at >= minute - 3600 else 180 if at >= minute - 21600 else 600
            buckets[step, at // step] = point
    return list(buckets.values())


class ResourceDiagnostics:
    def __init__(self, status_path=None, *, quality_history=None, backups=None, profiles=None,
                 proc=Path("/proc")):
        self.path = Path(status_path).absolute() if status_path else None
        self.history = quality_history
        self.proc = proc
        self._backups = BackupMonitor(backups)
        self.profiles = Path(profiles) if profiles else None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="inspector-resources", daemon=True)
        self._sampler = ResourceSampler(str(proc))
        self._previous = self._device = self._view = None
        self._series = deque(maxlen=1441)
        self._long = {}
        self._long_at = None
        self._profile_cache = {}
        self._next_history = self._next_files = 0

    def start(self):
        self._thread.start()
        self._backups.start()

    def stop(self):
        self._stop.set()
        self._backups.stop()
        self._thread.join(timeout=3)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.sample()
            except Exception as exc:
                # The last good sample expires independently. Never log filenames or data.
                logging.getLogger(__name__).warning("Diagnostika servera: %s", type(exc).__name__)
            self._stop.wait(15)

    def _record(self, now, current):
        if self.history and not self._series:
            # Bootstrap CPU after an Inspector restart; QualityHistory contains at most one day.
            with suppress(Exception):
                for p in self.history(1440)["points"]:
                    at = number(p.get("at"))
                    cpu = number(mapping(p.get("resources")).get("cpu_pct"), 100)
                    if at and now - 86400 <= at < now and cpu is not None:
                        self._series.append(dict(at=at, cpu_pct=cpu))
        if self._series and now // 60 == self._series[-1]["at"] // 60:
            self._series.pop()
        self._series.append(dict(at=now, **{k: v for k, v in current.items() if v is not None}))

    def sample(self, now=None):
        doc = _status(self.path)
        now = time.time() if now is None else now
        at = number(doc.get("at"))
        fresh = at and 0 <= now - at <= _FRESH
        host = mapping(doc.get("host")) if fresh else {}
        memory = mapping(doc.get("memory"))
        available = number(memory.get("available_mb")) if fresh else None
        total = number(host.get("mem_total_mb"))
        if available is not None and total and available > total:
            available = None
        disks = host.get("disks")
        disk = mapping(disks[0]) if isinstance(disks, list) and disks else {}
        capacity = number(disk.get("total_mb")) or None
        free = number(disk.get("free_mb"), capacity) if capacity else None
        local = self._sampler.sample({}, {}, {}, now)["host"]
        net = mapping(local.get("net"))
        device = _disk(self.proc, self.path.parent) if self.path else None
        dt = now - self._previous if self._previous is not None else 0
        interval = 0 < dt <= _FRESH
        read = write = None
        if interval and device and self._device and device[0] == self._device[0]:
            read = number((device[1] - self._device[1]) / dt)
            write = number((device[2] - self._device[2]) / dt)
        self._device, self._previous = device, now
        current = dict(cpu_pct=number(local.get("cpu_pct"), 100) if interval else None,
                       available_mb=available, total_mb=total or None,
                       headroom_mb=available - RESERVE_BASELINE_MB if available is not None else None,
                       disk_free_mb=free, disk_total_mb=capacity,
                       read_bps=read, write_bps=write,
                       rx_bps=number(net.get("rx_bytes_per_s")) if interval else None,
                       tx_bps=number(net.get("tx_bytes_per_s")) if interval else None)
        totals, pss = _process_totals(doc) if fresh else ({}, "unavailable")
        services, drift = _services(doc, self.proc, totals) if fresh else ([], None)
        alerts = doc.get("alerts") if fresh else None
        alert_count = len(alerts) if isinstance(alerts, list) and all(isinstance(a, str) for a in alerts) else None
        self._record(now, current)
        ram, incomplete = _ram_ranges(memory, now)
        if now >= self._next_files:
            self._profiles = profile_summary(self.profiles, now, cache=self._profile_cache)
            self._next_files = now + 60
        if self.path and now >= self._next_history:
            self._long = host_history(self.path.parent / "ram-history", now)
            self._long_at = now
            self._next_history = now + 900
        self._view = dict(sampled_at=now, host_at=at, current=current, services=services, drift=drift,
                          guard=_guard(memory, at) if fresh else None, alert_count=alert_count,
                          processes_at=number(memory.get("processes_at"), at) if fresh else None,
                          pss_state=pss, http_sources=_http_sources(doc, now) if fresh else [],
                          series=_series_for_wire(self._series, now), ram={**ram, **self._long},
                          ram_history_at=self._long_at, incomplete=incomplete, profiles=self._profiles)

    def snapshot(self, now=None):
        now = time.time() if now is None else now
        view = self._view or {}
        sampled, at = view.get("sampled_at"), view.get("host_at")
        fresh = sampled and 0 <= now - sampled <= _FRESH
        monitor = fresh and at and at <= sampled and 0 <= now - at <= _FRESH
        out = dict(view, now=now, baseline_mb=RESERVE_BASELINE_MB,
                   state="fresh" if fresh else "stale" if sampled else "unavailable",
                   monitor_state="fresh" if monitor else "stale" if at else "unavailable")
        # A newer host status may still carry the previous minute's process scan.
        scanned = out.pop("processes_at", None)
        if not monitor or not scanned or not 0 <= now - scanned < PROCESS_SCAN_SEC:
            out["pss_state"] = "unavailable"
            out["services"] = [{k: v for k, v in row.items()
                                if k not in ("rss_mb", "pss_mb", "rss_pids", "pss_pids", "pids")}
                               for row in view.get("services", [])]
        else:
            out["pss_expires_at"] = scanned + PROCESS_SCAN_SEC
        out["http_sources"] = [
            dict(row, expires_at=row["at"] + HTTP_FRESH_SEC)
            if row["at"] and 0 <= now - row["at"] < HTTP_FRESH_SEC else {**row, **_NO_HTTP}
            for row in view.get("http_sources", [])] if monitor else []
        if not monitor:
            current = _EMPTY.copy()
            if fresh:
                for key in ("cpu_pct", "rx_bps", "tx_bps", "read_bps", "write_bps"):
                    current[key] = view["current"][key]
            out.update(current=current, services=[], drift=None, guard=None, alert_count=None)
        out["backup"] = self._backups.snapshot(now) if fresh else {"state": "unavailable"}
        return out
