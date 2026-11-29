"""Zdroje inšpektora pre `quality.resources` v `/api/ops`: stav host monitora + chýbajúce lokálne merania.

Host monitor (`surebet-host-status/1`) dodá jednotky (CPU, pamäť, peak, reštarty) a statické údaje hosta.
Čo nehlási, domeria tento modul z `/proc`: aktuálne CPU %, PSI tlak (cpu/memory/io, `some`/`full`), swap
a agregovanú sieťovú priepustnosť bez `lo`. Merania sú intervalové delty, preto `ResourceSampler` drží
predchádzajúcu vzorku; prvé volanie vráti `None`, nie vymyslenú nulu. Bez `/proc` (napr. macOS) sú všetky
lokálne merania `None`.

Jednotky sa nedelia medzi stávkovky: jedna služba (napr. `browser@prematch`) obsluhuje viac zdrojov a podiel
CPU/RAM priradený jednej stávkovke by bol vymyslený údaj. CPU a pamäť ostávajú na úrovni jednotky a hosta;
`label` je len čitateľné meno jednotky bez `surebet-server-` a `.service`.

Omedzenie: `host` sa číta ako ten istý stroj, na ktorom beží inšpektor (tak ho nasadzuje
`docs/remote-server-deployment.md`); pri vzdialenom súbore `host-status` by lokálne `/proc` merania
opisovali iný stroj, preto `host.source` hovorí, ktoré zdroje sa naozaj použili.
"""
from __future__ import annotations

import math
import os
import platform
import time
from itertools import islice
from typing import Callable

UNIT_PREFIX = "surebet-server-"
MAX_ALERTS = 32
MAX_COUNTER_KEYS = 64
MAX_TEXT = 64


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _int(v) -> int | None:
    n = _num(v)
    return None if n is None else int(n)


def _text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _cpu(text: str | None) -> tuple[int, int] | None:
    """Prvý riadok `/proc/stat` -> (celkový čas, nečinný čas) v jednotkách jiffies; guest sa nepočíta."""
    if not text:
        return None
    for line in text.splitlines():
        parts = line.split()
        if parts[:1] != ["cpu"] or len(parts) < 9:
            continue
        try:
            fields = [int(x) for x in parts[1:9]]          # user nice system idle iowait irq softirq steal
        except ValueError:
            return None
        return sum(fields), fields[3] + fields[4]
    return None


def _net(text: str | None) -> tuple[int, int] | None:
    """`/proc/net/dev` -> (prijaté bajty, odoslané bajty) cez všetky rozhrania okrem `lo`."""
    if not text:
        return None
    rx = tx = 0
    found = False
    for line in text.splitlines()[2:]:
        name, _, rest = line.partition(":")
        fields = rest.split()
        if not rest or not fields or name.strip() == "lo" or len(fields) < 9:
            continue
        try:
            rx += int(fields[0])
            tx += int(fields[8])
        except ValueError:
            continue
        found = True
    return (rx, tx) if found else None


def _meminfo(text: str | None) -> dict[str, int] | None:
    if not text:
        return None
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        value = rest.split()
        if value and value[0].isdigit():
            out[key.strip()] = int(value[0])               # kB, ako ho udáva jadro
    return out or None


def _pressure(text: str | None) -> dict[str, dict[str, float | int]] | None:
    """`/proc/pressure/*` -> {some|full: {avg10, avg60, avg300, total}}; avg* sú percentá, total mikrosekundy."""
    if not text:
        return None
    out: dict[str, dict[str, float | int]] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        fields: dict[str, float | int] = {}
        for item in parts[1:]:
            key, _, raw = item.partition("=")
            try:
                if key in ("avg10", "avg60", "avg300"):
                    fields[key] = round(float(raw), 2)
                elif key == "total":
                    fields[key] = int(raw)
            except ValueError:
                continue
        if fields:
            out[parts[0]] = fields
    return out or None


def _loadavg(text: str | None) -> list[float] | None:
    if not text:
        return None
    parts = text.split()[:3]
    try:
        return [round(float(x), 2) for x in parts] if len(parts) == 3 else None
    except ValueError:
        return None


def _local(proc: str = "/proc") -> dict:
    """Jedno čítanie lokálnych zdrojov; chýbajúci súbor = `None` pre danú časť, nikdy výnimka."""
    def read(name: str) -> str | None:
        return _text(os.path.join(proc, name))
    return {"cpu": _cpu(read("stat")), "net": _net(read("net/dev")), "mem": _meminfo(read("meminfo")),
            "psi": {"cpu": _pressure(read("pressure/cpu")), "memory": _pressure(read("pressure/memory")),
                    "io": _pressure(read("pressure/io"))},
            "load": _loadavg(read("loadavg"))}


def _label(name: str) -> str:
    n = str(name)
    if n.startswith(UNIT_PREFIX):
        n = n[len(UNIT_PREFIX):]
    return n[:-len(".service")] if n.endswith(".service") else n


def _unit_rows(units: dict) -> list[dict]:
    rows = []
    for name in sorted(units):
        u = units[name]
        if not isinstance(u, dict):
            continue
        rows.append({"name": str(name), "label": _label(name),
                     "active": str(u.get("active") or ""), "sub": str(u.get("sub") or ""),
                     "main_pid": _int(u.get("main_pid")), "restarts": _int(u.get("restarts")),
                     "memory_mb": _num(u.get("memory_mb")), "memory_peak_mb": _num(u.get("memory_peak_mb")),
                     "memory_max_mb": _num(u.get("memory_max_mb")),
                     "cpu_pct": _num(u.get("cpu_pct")), "cpu_seconds": _num(u.get("cpu_seconds")),
                     "tasks": _int(u.get("tasks"))})
    return rows


def _bounded(obj, depth: int = 2, limit: int = MAX_COUNTER_KEYS) -> dict | None:
    """Cudzí slovník prejde do API len ako obmedzené skaláry/známe hĺbky; nič nesiaľuje ďalej."""
    if not isinstance(obj, dict):
        return None
    out = {}
    for key, value in islice(obj.items(), limit):
        if not isinstance(key, str) or not key or len(key) > MAX_TEXT:
            continue
        if isinstance(value, bool) or (isinstance(value, (int, float)) and math.isfinite(value)):
            out[key] = value
        elif isinstance(value, str) and len(value) <= MAX_TEXT:
            out[key] = value
        elif value is None:
            out[key] = None
        elif isinstance(value, dict) and depth > 0:
            out[key] = _bounded(value, depth - 1)
    return out


def _mb(kb: int | None) -> float | None:
    return round(kb / 1024.0, 1) if kb is not None else None


def _compose(host, histories, processing, now: float, local: dict, prev: dict | None) -> dict:
    view = host if isinstance(host, dict) else {}
    body = view.get("host") if isinstance(view.get("host"), dict) else None
    if body is None and isinstance(view.get("units"), dict) and "at" in view:
        body = view                                    # toleruj priamo telo host monitora
    body = body or {}
    file_host = body.get("host") if isinstance(body.get("host"), dict) else {}
    at = _num(body.get("at"))
    age = round(now - at, 1) if at is not None and 0 < at <= now else None

    cpu_pct = None
    cpu = local.get("cpu")
    prev_cpu = prev.get("cpu") if isinstance(prev, dict) else None
    if cpu and prev_cpu and isinstance(prev, dict) and _num(prev.get("at")) is not None:
        dt = now - float(prev["at"])
        d_total, d_idle = cpu[0] - prev_cpu[0], cpu[1] - prev_cpu[1]
        if dt > 0 and d_total > 0 and 0 <= d_idle <= d_total:
            cpu_pct = round((d_total - d_idle) / d_total * 100.0, 1)

    net = local.get("net")
    net_out = None
    if net:
        net_out = {"rx_bytes": net[0], "tx_bytes": net[1], "rx_bytes_per_s": None, "tx_bytes_per_s": None}
        prev_net = prev.get("net") if isinstance(prev, dict) else None
        if prev_net and isinstance(prev, dict) and _num(prev.get("at")) is not None:
            dt = now - float(prev["at"])
            if dt > 0 and net[0] >= prev_net[0] and net[1] >= prev_net[1]:
                net_out["rx_bytes_per_s"] = round((net[0] - prev_net[0]) / dt, 1)
                net_out["tx_bytes_per_s"] = round((net[1] - prev_net[1]) / dt, 1)

    mem = local.get("mem") or {}
    total_kb, avail_kb = mem.get("MemTotal"), mem.get("MemAvailable")
    swap_total_kb, swap_free_kb = mem.get("SwapTotal"), mem.get("SwapFree")
    mem_total_mb = _mb(total_kb) if total_kb is not None else _num(file_host.get("mem_total_mb"))
    mem_available_mb = _mb(avail_kb) if avail_kb is not None else _num(file_host.get("mem_available_mb"))
    if swap_total_kb is not None:
        swap_total_mb = _mb(swap_total_kb)
        swap_used_mb = _mb(swap_total_kb - swap_free_kb) if (
            swap_free_kb is not None and 0 <= swap_free_kb <= swap_total_kb) else None
        swap_used_pct = (round(swap_used_mb / swap_total_mb * 100.0, 1) if swap_total_mb else 0.0
                         ) if swap_used_mb is not None else None
    else:
        swap_total_mb, swap_used_mb, swap_used_pct = None, _num(file_host.get("swap_used_mb")), None
    mem_used_pct = (round((mem_total_mb - mem_available_mb) / mem_total_mb * 100.0, 1)
                    if mem_total_mb and mem_available_mb is not None else None)

    load = file_host.get("load")
    if not (isinstance(load, list) and all(_num(x) is not None for x in load)):
        load = local.get("load")
    alerts = body.get("alerts")
    alerts = [str(a)[:MAX_TEXT] for a in islice(alerts, MAX_ALERTS)] if isinstance(alerts, list) else []
    psi = local.get("psi") or {}
    measured = any(local.get(k) for k in ("cpu", "net", "mem")) or any(psi.values())

    host_out = {
        "configured": bool(view.get("configured", bool(body))),
        "error": view.get("error") if isinstance(view.get("error"), str) else None,
        "at": at, "age": age,
        "source": "host-status+local" if body and measured else ("host-status" if body else
                                                                 ("local" if measured else None)),
        "hostname": file_host.get("hostname") or platform.node(),
        "cpu_count": _int(file_host.get("cpu_count")) or os.cpu_count(),
        "load": load,
        "cpu_pct": cpu_pct,
        "mem_total_mb": mem_total_mb, "mem_available_mb": mem_available_mb, "mem_used_pct": mem_used_pct,
        "swap_total_mb": swap_total_mb, "swap_used_mb": swap_used_mb, "swap_used_pct": swap_used_pct,
        "disks": file_host.get("disks") if isinstance(file_host.get("disks"), list) else [],
        "psi": {"cpu": psi.get("cpu"), "memory": psi.get("memory"), "io": psi.get("io")},
        "net": net_out,
        "alerts": alerts,
    }
    return {"host": host_out, "units": _unit_rows(body.get("units") if isinstance(body.get("units"), dict) else {}),
            "history": _bounded(histories, limit=300), "processing": _bounded(processing)}


def resources(host: dict, histories: dict, processing: dict, now: float, *, proc: str = "/proc",
              prev: dict | None = None) -> dict:
    """Sekcia `quality.resources`: `host` = `hub.host_view()`, `histories`/`processing` = ohraničené súhrny
    rodiča, `prev` = predchádzajúca vzorka (`{"at", "cpu", "net"}`) pre intervalové delty."""
    return _compose(host, histories, processing, float(now), _local(proc), prev)


class ResourceSampler:
    """Drží predchádzajúcu vzorku `/proc`, aby CPU % a sieťové tempo boli intervalové delty, nie od bootu."""

    def __init__(self, proc: str = "/proc", clock: Callable[[], float] = time.time):
        self._proc, self._clock, self._prev = proc, clock, None

    def sample(self, host: dict, histories: dict, processing: dict, now: float | None = None) -> dict:
        now = self._clock() if now is None else float(now)
        local = _local(self._proc)
        out = _compose(host, histories, processing, now, local, self._prev)
        self._prev = {"at": now, "cpu": local["cpu"], "net": local["net"]}
        return out
