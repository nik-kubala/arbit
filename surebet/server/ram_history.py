"""Trvalá ohraničená 14-dňová história RAM na službu + reader counters (C13).

Doplnok k nízko-latenčnej `history.json` (tá sa prepisuje celá pri každom polle
a rotovala po ~32 min). Táto história je append-only NDJSON po denných súboroch
s oddelenými streamami podľa cadencie:

    host-YYYY-MM-DD.ndjson    – 5 s  {at, av, cp, mp}  (MemAvailable MB, CPU/mem PSI)
    svc-YYYY-MM-DD.ndjson     – 15 s {at, u: {unit: [mem_mb, anon_mb, main_pid]}}
    rss-YYYY-MM-DD.ndjson     – 60 s {at, u: {unit: [rss_mb, pss_mb]}}  (agregát zo scanu)
    readers-YYYY-MM-DD.ndjson – pri zmene {at, role, pid, ...counts}

Kľúčové vlastnosti:
- Reserve = headroom nad `collection_guard.MIN_AVAILABLE_GIB * 1024` MB (nie ľubovoľný prah).
- MainPID zmena = hranica trendu (reštart); growth sa nepremostí cez zmenu PID.
- Reader zápisy deduplikované podľa (role, at, pid) pri zápise, nie až pri čítaní.
- Veľkosť sa kontroluje PRED appendom; súbory 0600, bez nasledovania symlinkov (O_NOFOLLOW).
- Preagregácia streamuje riadok po riadku – nikdy nenačíta celý raw do RAM.
- Chýbajúci/poškodený/plný disk = tiché preskočenie, nikdy pád monitora.
- Príkazový riadok procesov sa nikdy neotvára; len štandardná knižnica.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from .collection_guard import MIN_AVAILABLE_GIB

# --- Reserve: headroom nad guard prahom --------------------------------------
RESERVE_BASELINE_MB = float(MIN_AVAILABLE_GIB * 1024)   # 8 GiB = 8192 MB
RESERVE_WARN_HEADROOM_MB = 1024.0    # warn pri headroom < 1 GiB nad guard prahom
RESERVE_FALL_SEC = 3600.0            # trend: porovnanie s hodnotou ~1 h dozadu
RESERVE_FALL_MB = 512.0              # pokles headroom o viac = "falling"

# --- Stropy a retention -------------------------------------------------------
RETENTION_DAYS = 14
# Projekcia: 32 služieb × 5760 vzoriek/deň (15 s) × ~70 B = ~13 MB/deň svc
#            + host 17280 × ~50 B = ~0,9 MB/deň + rss ~0,6 MB/deň + readers
#            → ~15 MB/deň × 14 dní = ~210 MB; stropy s rezervou:
MAX_FILE_BYTES = 16 * 1024 * 1024       # 16 MiB na denný súbor (pred appendom)
TOTAL_MAX_BYTES = 256 * 1024 * 1024     # 256 MiB celý adresár (14 dní + rezerva)
ROLLUP_SEC = 300.0                       # prune + invalidácia cache ~5 min
ROLLUP_CACHE_SEC = 240.0                 # cache preagregovaného výstupu pre status

# --- Preagregačné okná pre status (ohraničený počet bodov) -------------------
RANGES: tuple[tuple[str, float, float, int], ...] = (
    ("1h", 3600.0, 300.0, 12),     # 5-min buckety
    ("6h", 21600.0, 900.0, 24),    # 15-min buckety
    ("24h", 86400.0, 3600.0, 24),  # 1-h buckety
)

# --- Sustained growth z durable histórie (per služba, MainPID-aware) ----------
GROWTH_MIN_SPAN_SEC = 3600.0      # aspoň hodina dát v jednom PID segmente
GROWTH_MIN_DELTA_MB = 100.0       # a aspoň taký nárast
GROWTH_MIN_UP_RATIO = 0.6         # väčšina krokov nahor
GROWTH_MAX_GAP_SEC = 900.0        # väčšia medzera = reštart/výpadok, rad sa preruší

# --- reader-memory.json kontrakt ----------------------------------------------
READER_ROLES = ("inspector", "scanner")
READER_MAX_AGE_SEC = 150.0        # vzorka staršia = neplatná (nie nula!)
READER_MAX_FUTURE_SEC = 30.0      # tolerancia hodín; viac v budúcnosti = neplatná
READER_ARENA_MAX_AGE_SEC = 600.0  # arena polia staršie = ignoruj
READER_FILE_MAX_BYTES = 64 * 1024
READER_COUNT_FIELDS = ("fixtures", "markets", "selections", "vector_pairs",
                       "vector_fixtures", "allocated_blocks")

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_STREAM_RE = re.compile(r"(host|svc|rss|readers)-(\d{4}-\d{2}-\d{2})\.ndjson$")

# Prioritné služby pre UI (zvyšok sa agreguje do "other")
PRIORITY_UNITS = ("surebet-server-inspector.service", "surebet-server-scanner.service")


def _day_stamp(epoch: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(epoch))


def _day_epoch(stamp: str) -> float | None:
    m = _DATE_RE.fullmatch(stamp)
    if not m:
        return None
    try:
        return time.mktime((int(m.group(1)), int(m.group(2)), int(m.group(3)),
                            0, 0, 0, 0, 0, -1))
    except (ValueError, OverflowError):
        return None


def _safe_num(v: Any, ndigits: int = 1) -> float | None:
    """Konečné nezáporné číslo alebo None (nikdy vymyslená nula, nikdy NaN/inf)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    if not math.isfinite(f) or f < 0:
        return None
    return round(f, ndigits)


def _safe_int(v: Any) -> int | None:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        return None
    return v


# === Bezpečný append-only zápis (0600, O_NOFOLLOW, bytes PRED zápisom) ========

def _append_line(path: Path, line: str, max_bytes: int) -> bool:
    """Atomický append jedného riadku so stropom kontrolovaným PRED zápisom.
    Súbor 0600, O_NOFOLLOW (žiadny symlink). Chyba = False, nikdy výnimka."""
    try:
        parent = path.parent
        parent.mkdir(parents=True, exist_ok=True)
        # Kontrola symlinku a veľkosti PRED otvorením
        if path.is_symlink():
            return False
        try:
            current_size = path.stat().st_size
        except OSError:
            current_size = 0
        encoded = (line + "\n").encode("utf-8")
        if current_size + len(encoded) > max_bytes:
            return False     # strop by sa prekročil – nezapisuj
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


# === Append funkcie pre jednotlivé streamy ====================================

def append_host(directory: str | Path, at: float, available_mb: float | None,
                cpu_psi: float | None, mem_psi: float | None) -> bool:
    """5 s host vzorka: MemAvailable + CPU/memory PSI some avg10."""
    try:
        rec: dict[str, Any] = {"at": float(at)}
        av = _safe_num(available_mb, 1)
        cp = _safe_num(cpu_psi, 2)
        mp = _safe_num(mem_psi, 2)
        if av is not None:
            rec["av"] = av
        if cp is not None:
            rec["cp"] = cp
        if mp is not None:
            rec["mp"] = mp
        if len(rec) == 1:
            return False
        return _append_line(Path(directory) / f"host-{_day_stamp(at)}.ndjson",
                            json.dumps(rec, separators=(",", ":")), MAX_FILE_BYTES)
    except (OSError, ValueError, TypeError):
        return False


def append_service(directory: str | Path, at: float,
                   units: dict[str, tuple[float | None, float | None, int | None]]) -> bool:
    """15 s service vzorka: {unit: (memory_mb, anon_mb, main_pid)} z systemctl+cgroup."""
    try:
        u: dict[str, list[Any]] = {}
        for name, (mem_mb, anon_mb, main_pid) in units.items():
            m = _safe_num(mem_mb, 1)
            a = _safe_num(anon_mb, 1)
            p = main_pid if isinstance(main_pid, int) and not isinstance(main_pid, bool) and main_pid > 0 else None
            if m is None and a is None and p is None:
                continue
            u[str(name)] = [m, a, p]
        if not u:
            return False
        rec = {"at": float(at), "u": u}
        return _append_line(Path(directory) / f"svc-{_day_stamp(at)}.ndjson",
                            json.dumps(rec, separators=(",", ":")), MAX_FILE_BYTES)
    except (OSError, ValueError, TypeError):
        return False


def append_rss(directory: str | Path, at: float,
               units: dict[str, tuple[float | None, float | None]]) -> bool:
    """60 s RSS/PSS agregát per služba (suma cez PIDy zo scan_processes)."""
    try:
        u: dict[str, list[Any]] = {}
        for name, (rss_mb, pss_mb) in units.items():
            r = _safe_num(rss_mb, 1)
            p = _safe_num(pss_mb, 1)
            if r is None and p is None:
                continue
            u[str(name)] = [r, p]
        if not u:
            return False
        rec = {"at": float(at), "u": u}
        return _append_line(Path(directory) / f"rss-{_day_stamp(at)}.ndjson",
                            json.dumps(rec, separators=(",", ":")), MAX_FILE_BYTES)
    except (OSError, ValueError, TypeError):
        return False


# === reader-memory.json ========================================================

def validate_reader_sample(body: Any, *, role: str, now: float,
                           active_main_pid: int | None) -> dict[str, Any] | None:
    """Validácia reader-memory.json. Vráti sanitizovaný záznam alebo None.
    Count polia môžu byť null (neznáme) – nikdy sa nekoerčujú na nulu.
    Vyžaduje platný active_main_pid (0/None = jednotka nebeží → None)."""
    if not isinstance(body, dict):
        return None
    if body.get("version") != 1:
        return None
    pid = body.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    # Vyžaduj platný aktívny MainPID – bez neho nevieme overiť čerstvosť
    if active_main_pid is None or active_main_pid <= 0:
        return None
    if pid != active_main_pid:
        return None     # PID nesedí s bežiacou jednotkou = stale súbor po reštarte
    at = body.get("at")
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    at_f = float(at)
    if not math.isfinite(at_f):
        return None
    if at_f > now + READER_MAX_FUTURE_SEC:
        return None
    if now - at_f > READER_MAX_AGE_SEC:
        return None
    out: dict[str, Any] = {"version": 1, "pid": pid, "at": at_f, "role": role}
    for field in READER_COUNT_FIELDS:
        out[field] = _safe_int(body.get(field))   # null ostáva null
    arena: dict[str, Any] = {}
    arena_at = body.get("arena_at")
    arena_at_f = (float(arena_at) if isinstance(arena_at, (int, float))
                  and not isinstance(arena_at, bool) and math.isfinite(float(arena_at))
                  else None)
    arena_fresh = (arena_at_f is not None
                   and 0 <= now - arena_at_f <= READER_ARENA_MAX_AGE_SEC)
    if arena_fresh:
        for field in ("arena_count", "arena_used_bytes", "arena_bytes"):
            val = _safe_int(body.get(field))
            if val is not None:
                arena[field] = val
        arena["arena_at"] = arena_at_f
    if arena:
        out["arena"] = arena
    return out


def read_reader_memory(state_dir: str | Path, role: str, *,
                       now: float, active_main_pid: int | None) -> dict[str, Any] | None:
    """Prečíta a validuje `<state_dir>/<role>/reader-memory.json`. Bezpečne."""
    if role not in READER_ROLES:
        return None
    path = Path(state_dir) / role / "reader-memory.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > READER_FILE_MAX_BYTES:
            return None
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return validate_reader_sample(body, role=role, now=now,
                                  active_main_pid=active_main_pid)


# === Retention a stropy ========================================================

def prune(directory: str | Path, *, now: float | None = None) -> dict[str, int]:
    """Zmaže súbory staršie než RETENTION_DAYS a pri prekročení TOTAL_MAX_BYTES
    aj najstaršie dni navyše. Nikdy nevyhodí."""
    now = now if now is not None else time.time()
    cutoff = now - RETENTION_DAYS * 86400.0
    removed = 0
    freed = 0
    try:
        base = Path(directory)
        if not base.is_dir():
            return {"removed_files": 0, "freed_bytes": 0}
        entries: list[tuple[float, Path]] = []
        for p in base.iterdir():
            if not p.is_file() or p.is_symlink():
                continue
            m = _STREAM_RE.match(p.name)
            if not m:
                continue
            day = _day_epoch(m.group(2))
            if day is None:
                continue
            entries.append((day, p))
        for day, p in entries:
            if day + 86400.0 < cutoff:
                try:
                    freed += p.stat().st_size
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        entries = [(d, p) for d, p in entries if p.exists()]
        entries.sort(key=lambda t: t[0])
        total = 0
        sizes: dict[Path, int] = {}
        for _, p in entries:
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            sizes[p] = sz
            total += sz
        if total > TOTAL_MAX_BYTES:
            for _, p in entries:
                if total <= TOTAL_MAX_BYTES:
                    break
                sz = sizes.get(p, 0)
                try:
                    p.unlink()
                    total -= sz
                    freed += sz
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return {"removed_files": removed, "freed_bytes": freed}


# === Stream preagregácia (riadok po riadku, nikdy celý raw do RAM) ============

def _stream_files(directory: Path, prefix: str, since: float, until: float):
    """Generátor platných JSON záznamov z denných súborov daného streamu.
    Streamuje riadok po riadku – nepamätá si celý obsah."""
    try:
        if not directory.is_dir():
            return
        for p in sorted(directory.glob(f"{prefix}-*.ndjson")):
            m = _STREAM_RE.match(p.name)
            if not m or m.group(1) != prefix:
                continue
            day = _day_epoch(m.group(2))
            if day is None or day > until or day + 86400.0 < since:
                continue
            if p.is_symlink():
                continue
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        at = rec.get("at")
                        if isinstance(at, bool) or not isinstance(at, (int, float)):
                            continue
                        at_f = float(at)
                        if not math.isfinite(at_f) or at_f < since or at_f > until:
                            continue
                        yield rec
            except OSError:
                continue
    except OSError:
        return


class _BucketAccumulator:
    """Akumuluje hodnoty do pevných časových bucketa bez uloženia raw dát."""

    def __init__(self, since: float, bucket_sec: float, until: float):
        self.since = since
        self.bucket_sec = bucket_sec
        self.until = until
        self.buckets: dict[int, dict[str, Any]] = {}

    def _idx(self, at: float) -> int:
        return int((at - self.since) // self.bucket_sec)

    def add_host(self, at: float, av: float | None) -> None:
        idx = self._idx(at)
        b = self.buckets.setdefault(idx, {"av_sum": 0.0, "av_n": 0, "units": {}})
        if av is not None:
            b["av_sum"] += av
            b["av_n"] += 1

    def add_service(self, at: float, unit: str, mem_mb: float | None) -> None:
        idx = self._idx(at)
        b = self.buckets.setdefault(idx, {"av_sum": 0.0, "av_n": 0, "units": {}})
        if mem_mb is not None:
            agg = b["units"].setdefault(unit, [0.0, 0])
            agg[0] += mem_mb
            agg[1] += 1

    def points(self, max_points: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx in sorted(self.buckets):
            b = self.buckets[idx]
            at = min(self.since + (idx + 0.5) * self.bucket_sec, self.until)
            pt: dict[str, Any] = {"at": round(at, 1)}
            if b["av_n"]:
                pt["available_mb"] = round(b["av_sum"] / b["av_n"], 1)
            units_out = {k: round(v[0] / v[1], 1)
                         for k, v in sorted(b["units"].items()) if v[1]}
            if units_out:
                pt["units_mb"] = units_out
            out.append(pt)
        if len(out) > max_points:
            step = len(out) / max_points
            out = [out[min(len(out) - 1, int(i * step))] for i in range(max_points)]
        return out


def _reserve_from_stream(directory: Path, *, now: float) -> dict[str, Any]:
    """Reserve = headroom nad MIN_AVAILABLE_GIB*1024 MB zo streamu host vzoriek.
    Streamuje len posledných ~2 h (na trend stačí)."""
    since = now - 2 * 3600.0
    samples: list[tuple[float, float]] = []
    for rec in _stream_files(directory, "host", since, now):
        av = _safe_num(rec.get("av"), 1)
        if av is not None:
            samples.append((float(rec["at"]), av))
    if not samples:
        return {"level": "unknown", "headroom_mb": None, "available_mb": None,
                "baseline_mb": RESERVE_BASELINE_MB, "trend": None, "at": None}
    samples.sort()
    latest_at, latest_av = samples[-1]
    headroom = latest_av - RESERVE_BASELINE_MB
    # Level podľa headroom voči guard prahu
    if headroom < 0:
        level = "critical"       # pod guard prahom (guard by už STOP-ol)
    elif headroom < RESERVE_WARN_HEADROOM_MB:
        level = "warn"           # blízko guard prahu
    else:
        level = "ok"
    # Trend: zmena headroom za ~1 h
    trend = "stable"
    target = latest_at - RESERVE_FALL_SEC
    past = [av for t, av in samples if t <= target]
    if past:
        drop = (past[-1] - RESERVE_BASELINE_MB) - headroom
        if drop > RESERVE_FALL_MB:
            trend = "falling"
            if level == "ok":
                level = "warn"
        elif drop < -RESERVE_FALL_MB:
            trend = "rising"
    # Čerstvosť: ak najnovšia vzorka je staršia než 5 min, údaj je stale
    if now - latest_at > 300.0:
        return {"level": "unknown", "headroom_mb": None, "available_mb": None,
                "baseline_mb": RESERVE_BASELINE_MB, "trend": None, "at": round(latest_at, 1),
                "stale": True}
    return {"level": level, "headroom_mb": round(headroom, 1),
            "available_mb": latest_av, "baseline_mb": RESERVE_BASELINE_MB,
            "trend": trend, "at": round(latest_at, 1)}


def _detect_growth_from_stream(directory: Path, *, now: float) -> list[dict[str, Any]]:
    """Udržaný rast per služba zo svc streamu; MainPID-aware (zmena PID = hranica).
    Streamuje posledných 24 h, sleduje segmenty podľa (unit, main_pid)."""
    since = now - 86400.0
    # series[(unit, pid)] = [(at, mem_mb), ...]
    series: dict[tuple[str, int], list[tuple[float, float]]] = {}
    for rec in _stream_files(directory, "svc", since, now):
        at = float(rec["at"])
        units = rec.get("u")
        if not isinstance(units, dict):
            continue
        for name, vals in units.items():
            if not isinstance(vals, list) or len(vals) < 3:
                continue
            mem = _safe_num(vals[0], 1)
            pid = vals[2] if isinstance(vals[2], int) and not isinstance(vals[2], bool) and vals[2] > 0 else None
            if mem is None or pid is None:
                continue
            series.setdefault((str(name), pid), []).append((at, mem))
    out: list[dict[str, Any]] = []
    for (unit, pid), points in series.items():
        points.sort()
        # Segmenty oddelené medzerou > GROWTH_MAX_GAP_SEC
        segments: list[list[tuple[float, float]]] = []
        current: list[tuple[float, float]] = []
        for pt in points:
            if current and pt[0] - current[-1][0] > GROWTH_MAX_GAP_SEC:
                segments.append(current)
                current = []
            current.append(pt)
        if current:
            segments.append(current)
        seg = segments[-1] if segments else []
        if len(seg) < 4:
            continue
        span = seg[-1][0] - seg[0][0]
        delta = seg[-1][1] - seg[0][1]
        if span < GROWTH_MIN_SPAN_SEC or delta < GROWTH_MIN_DELTA_MB:
            continue
        ups = sum(1 for (_, a), (_, b) in zip(seg, seg[1:]) if b > a)
        if ups / max(1, len(seg) - 1) < GROWTH_MIN_UP_RATIO:
            continue
        if now - seg[-1][0] > GROWTH_MAX_GAP_SEC:
            continue     # služba nebeží / dáta sú staré
        out.append({"unit": unit, "pid": pid, "from_mb": round(seg[0][1], 1),
                    "to_mb": round(seg[-1][1], 1), "since": round(seg[0][0], 1)})
    out.sort(key=lambda r: r["unit"])
    return out


def read_preaggregated(directory: str | Path, *, now: float) -> dict[str, Any]:
    """Ohraničený preagregovaný výstup pre status.json. Streamuje, nikdy nevyhodí.
    oldest/newest sa počítajú z filtrovaného streamu, nie z seek na súbore."""
    base = Path(directory)
    oldest = now - RANGES[-1][1]     # 24 h okno pre status

    # Preagregácia jednotlivých rozsahov streamovaním + zber oldest/newest
    ranges: dict[str, Any] = {}
    oldest_at: float | None = None
    newest_at: float | None = None

    for key, span, bucket, max_pts in RANGES:
        since = now - span
        acc = _BucketAccumulator(since, bucket, now)
        # Host dáta (MemAvailable) do bucketa + oldest/newest tracking
        for rec in _stream_files(base, "host", since, now):
            at = float(rec["at"])
            av = _safe_num(rec.get("av"), 1)
            acc.add_host(at, av)
            if oldest_at is None or at < oldest_at:
                oldest_at = at
            if newest_at is None or at > newest_at:
                newest_at = at
        # Service dáta (MemoryCurrent) do bucketa + oldest/newest tracking
        for rec in _stream_files(base, "svc", since, now):
            at = float(rec["at"])
            units = rec.get("u")
            if isinstance(units, dict):
                for name, vals in units.items():
                    if isinstance(vals, list) and len(vals) >= 1:
                        mem = _safe_num(vals[0], 1)
                        acc.add_service(at, str(name), mem)
            if oldest_at is None or at < oldest_at:
                oldest_at = at
            if newest_at is None or at > newest_at:
                newest_at = at
        ranges[key] = acc.points(max_pts)

    if oldest_at is None and newest_at is None:
        return {"available": False, "ranges": {},
                "reserve": {"level": "unknown", "headroom_mb": None,
                             "baseline_mb": RESERVE_BASELINE_MB},
                "growth": [], "oldest_at": None, "newest_at": None}

    return {
        "available": True,
        "ranges": ranges,
        "reserve": _reserve_from_stream(base, now=now),
        "growth": _detect_growth_from_stream(base, now=now),
        "oldest_at": round(oldest_at, 1) if oldest_at else None,
        "newest_at": round(newest_at, 1) if newest_at else None,
    }


def read_reader_history(directory: str | Path, *, role: str, now: float,
                        since: float | None = None) -> list[dict[str, Any]]:
    """Deduplikované validné reader vzorky za okno (pre backend telemetry)."""
    since = since if since is not None else now - 86400.0
    base = Path(directory)
    seen: set[tuple[str, float, int]] = set()
    out: list[dict[str, Any]] = []
    for rec in _stream_files(base, "readers", since, now):
        if rec.get("role") != role:
            continue
        at = rec.get("at")
        pid = rec.get("pid")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        if isinstance(pid, bool) or not isinstance(pid, int):
            continue
        key = (role, float(at), pid)
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    out.sort(key=lambda r: float(r["at"]))
    return out


# === Vysokúrovňový helper pre monitor ==========================================

class DurableRamHistory:
    """Zapuzdruje append + periodický prune + cache pre status.

    - `record_host()` volá monitor pri každom cheap host polle (~5 s)
    - `record_service()` pri full polle (~15 s, zo systemctl + cgroup)
    - `record_rss()` pri fresh process scane (~60 s)
    - `record_reader()` pri zmene reader súboru (dedup na zápise)
    - `snapshot()` pri zostavovaní statusu (cache, prepočet max raz za 240 s)
    """

    def __init__(self, directory: str | Path, *, clock: Callable[[], float] = time.time):
        self.dir = Path(directory)
        self._clock = clock
        self._last_rollup_at = 0.0
        self._cache: dict[str, Any] | None = None
        self._cache_at = 0.0
        # Dedup reader zápisov: role -> (at, pid) posledného zapísaného
        self._last_reader: dict[str, tuple[float, int]] = {}

    def _maybe_rollup(self, at: float) -> None:
        if at - self._last_rollup_at >= ROLLUP_SEC:
            self._last_rollup_at = at
            prune(self.dir, now=at)
            self._cache = None

    def record_host(self, at: float, available_mb: float | None,
                    cpu_psi: float | None, mem_psi: float | None) -> None:
        append_host(self.dir, at, available_mb, cpu_psi, mem_psi)
        self._maybe_rollup(at)

    def record_service(self, at: float,
                       units: dict[str, tuple[float | None, float | None, int | None]]) -> None:
        append_service(self.dir, at, units)
        self._maybe_rollup(at)

    def record_rss(self, at: float,
                   units: dict[str, tuple[float | None, float | None]]) -> None:
        append_rss(self.dir, at, units)
        self._maybe_rollup(at)

    def record_reader(self, sample: dict[str, Any] | None) -> None:
        """Zapíše reader vzorku len ak sa zmenila (role, at, pid).
        NEinvalidate rollup cache – reader dáta neovplyvňujú RAM preagregáciu."""
        if not isinstance(sample, dict):
            return
        role = sample.get("role")
        at = sample.get("at")
        pid = sample.get("pid")
        if not isinstance(role, str) or not isinstance(at, (int, float)) \
                or isinstance(at, bool) or not isinstance(pid, int) or isinstance(pid, bool):
            return
        key = (float(at), pid)
        if self._last_reader.get(role) == key:
            return     # duplicatesa – nezapisuj
        if append_reader_sample(self.dir, sample):
            self._last_reader[role] = key

    def snapshot(self, now: float) -> dict[str, Any]:
        if self._cache is None or now - self._cache_at >= ROLLUP_CACHE_SEC:
            self._cache = read_preaggregated(self.dir, now=now)
            self._cache_at = now
        return self._cache


def append_reader_sample(directory: str | Path, sample: dict[str, Any] | None) -> bool:
    """Validovaný reader záznam do dnešného readers súboru."""
    if not isinstance(sample, dict):
        return False
    try:
        at = float(sample.get("at") or 0)
        if at <= 0 or not math.isfinite(at):
            return False
        day = _day_stamp(at)
        return _append_line(Path(directory) / f"readers-{day}.ndjson",
                            json.dumps(sample, separators=(",", ":")),
                            MAX_FILE_BYTES)
    except (OSError, ValueError, TypeError):
        return False
