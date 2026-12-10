"""Pomocné čítania pre rozšírenie monitora (`memory.guard` + `memory.growth`).

Len štandardná knižnica. Číta len ohraničený výstup `journalctl` pre guard
jednotku; príkazový riadok procesov nikdy neotvára. Neznáma hodnota je `None`.
Procesy, PSI, swap a veľkosti číta priamo `surebet/server/monitor.py`.
"""
from __future__ import annotations

import math
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

GUARD_UNIT = "surebet-server-collection-guard.service"
APPROVAL_PATH = "/run/surebet-server/live-approved"
JOURNAL_LINES = 200
JOURNAL_MAX_BYTES = 256 * 1024
JOURNAL_CHECK_SEC = 300.0
REASON_MAX_CHARS = 240
STATUS_SAMPLES = 80
_STOP_MARKER = "STOP prevádzkového zberu:"
_ISO_RE = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2}|Z)?)")


def _timestamp(raw: str) -> float | None:
    text = raw.strip()
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        moment = None
    if moment is None:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                    "%Y-%m-%d %H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S%z",
                    "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                moment = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return moment.timestamp()


def parse_guard_journal(text: str) -> tuple[float | None, str | None]:
    """Posledný `STOP prevádzkového zberu: …` → (epoch|None, dôvod|None)."""
    found_at: float | None = None
    found_reason: str | None = None
    for line in text.splitlines():
        pos = line.find(_STOP_MARKER)
        if pos < 0:
            continue
        reason = line[pos + len(_STOP_MARKER):].strip()[:REASON_MAX_CHARS]
        if not reason:
            continue
        m = _ISO_RE.search(line[:pos])
        stamp = _timestamp(m.group(1)) if m else None
        found_at, found_reason = stamp, reason
    return found_at, found_reason


def read_guard_journal(runner: Callable[[list[str]], str] | None = None,
                       lines: int = JOURNAL_LINES) -> tuple[float | None, str | None]:
    """Ohraničený pohľad do žurnálu; nečitateľný žurnál = (None, None), nikdy pád."""
    argv = ["journalctl", "-u", GUARD_UNIT, "-n", str(max(1, int(lines))),
            "--no-pager", "-o", "short-iso"]
    try:
        if runner is not None:
            text = runner(argv)
        else:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=5)
            text = r.stdout
    except (OSError, subprocess.SubprocessError):
        return None, None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return parse_guard_journal(str(text)[:JOURNAL_MAX_BYTES])


def approved_state(approval_path: str | Path = APPROVAL_PATH) -> bool | None:
    try:
        return Path(approval_path).is_file()
    except OSError:
        return None


def guard_info(units_raw: dict[str, Any] | None = None, *,
               approval_path: str | Path = APPROVAL_PATH,
               last_stop_at: float | None = None,
               last_stop_reason: str | None = None) -> dict[str, Any]:
    state = "unknown"
    entry = (units_raw or {}).get(GUARD_UNIT) if isinstance(units_raw, dict) else None
    if isinstance(entry, dict) and entry:
        state = str(entry.get("ActiveState") or "unknown")
    return {"state": state, "approved": approved_state(approval_path),
            "last_stop_at": last_stop_at,
            "last_stop_reason": (str(last_stop_reason)[:REASON_MAX_CHARS]
                                 if last_stop_reason else None)}


def _rss_series(samples: list[dict[str, Any]]) -> tuple[dict[str, list[tuple[float, float]]], float | None]:
    series: dict[str, list[tuple[float, float]]] = {}
    last_at: float | None = None
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        at = sample.get("at")
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            continue
        last_at = float(at) if last_at is None else max(last_at, float(at))
        mem = sample.get("memory") if isinstance(sample.get("memory"), dict) else {}
        procs = mem.get("processes") if isinstance(mem.get("processes"), dict) else {}
        rss = sample.get("rss") if isinstance(sample.get("rss"), dict) else {}
        source = procs or rss
        for key, value in source.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool) \
                    and math.isfinite(float(value)):
                series.setdefault(str(key), []).append((float(at), float(value)))
    return series, last_at


def compute_growth(samples: list[dict[str, Any]], *, min_span_sec: float = 180.0,
                   min_delta_mb: float = 50.0, min_steps: int = 4,
                   min_up_ratio: float = 0.6) -> list[dict[str, Any]]:
    """Udržaný rast jedného PID: dlhý rad, väčšina krokov nahor, delta ≥ prah.

    Kľúč `unit#pid` = presne jeden proces a musí byť aj v poslednej vzorke —
    reštart (iné PID) ani zmiznutý proces rad netvorí. Názov `growth`, nie leak.
    """
    series, last_at = _rss_series(samples)
    out: list[dict[str, Any]] = []
    for key, points in series.items():
        unit, sep, pid_text = key.rpartition("#")
        if not sep:
            continue
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        points = sorted(points)
        if len(points) < min_steps or last_at is None or points[-1][0] < last_at:
            continue
        if points[-1][0] - points[0][0] < min_span_sec \
                or points[-1][1] - points[0][1] < min_delta_mb:
            continue
        ups = sum(1 for (_, a), (_, b) in zip(points, points[1:]) if b > a)
        if ups / max(1, len(points) - 1) < min_up_ratio:
            continue
        out.append({"unit": unit, "pid": pid,
                    "from_mb": round(points[0][1], 1), "to_mb": round(points[-1][1], 1),
                    "since": points[0][0]})
    out.sort(key=lambda r: (r["unit"], r["pid"]))
    return out
