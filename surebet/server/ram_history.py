"""Trvalá ohraničená 14-dňová história RAM na službu + čítače čitateľov.

Doplnok k nízko-latenčnej `history.json` (Tá sa prepisuje celá pri každom polle
a rotovala po ~32 min; táto história je append-only NDJSON po denných súboroch,
nikdy sa neprepisuje celá, má pevný retention 14 dní a stropy veľkosti.)

Layout pod `--ram-history-dir` (predvolene `<history parent>/ram-history/`):
    raw-YYYY-MM-DD.ndjson      – append-only vzorky {at, available_mb, units_mb}
    readers-YYYY-MM-DD.ndjson  – append-only validné vzorky reader-memory.json

Číta len vlastný adresár; príkazový riadok procesov nikdy neotvára. Chýbajúci,
poškodený alebo plný disk = ticho preskočiť zápis/čítanie, nikdy pád monitora.
Len štandardná knižnica.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

# --- Stropy a retention -------------------------------------------------------
RETENTION_DAYS = 14
RAW_MAX_FILE_BYTES = 2 * 1024 * 1024       # denný raw súbor; pri prekročení sa nové vzorky zahodia
READERS_MAX_FILE_BYTES = 1 * 1024 * 1024   # denný readers súbor
TOTAL_MAX_BYTES = 24 * 1024 * 1024         # celý adresár; pri prekročení sa mažú najstaršie dni
ROLLUP_SEC = 300.0                          # prepočet trendov/preagregácií ~5 min
ROLLUP_CACHE_SEC = 240.0                    # cache preagregovaného výstupu pre status

# --- Preagregačné okná pre status (ohraničený počet bodov) -------------------
RANGES: tuple[tuple[str, float, float, int], ...] = (
    # (kľúč, pokrytie_sec, bucket_sec, max_bodov)
    ("1h", 3600.0, 300.0, 12),     # 5-min buckety
    ("6h", 21600.0, 900.0, 24),    # 15-min buckety
    ("24h", 86400.0, 3600.0, 24),  # 1-h buckety
)

# --- Reserve warning (MemAvailable trend z durable histórie) ------------------
RESERVE_WARN_MB = 2048.0          # pod touto hranicou voľnej RAM = warn
RESERVE_CRITICAL_MB = 1024.0      # pod touto hranicou = critical
RESERVE_FALL_SEC = 3600.0         # pokles za poslednú hodinu…
RESERVE_FALL_MB = 512.0           # …o viac než toto = warn "klesá"

# --- Sustained growth z durable histórie (per služba, restart-aware) ----------
GROWTH_MIN_SPAN_SEC = 3600.0      # aspoň hodina dát
GROWTH_MIN_DELTA_MB = 100.0       # a aspoň taký nárast
GROWTH_MIN_UP_RATIO = 0.6         # väčšina krokov nahor
GROWTH_MAX_GAP_SEC = 900.0        # väčšia medzera = reštart/výpadok, rad sa preruší

# --- reader-memory.json kontrakt ----------------------------------------------
READER_ROLES = ("inspector", "scanner")
READER_MAX_AGE_SEC = 150.0        # vzorka staršia = neplatná (nie nula!)
READER_MAX_FUTURE_SEC = 30.0      # tolerancia hodín; viac v budúcnosti = neplatná
READER_ARENA_HOLD_SEC = 300.0     # arena polia sa držia max 5 min od poslednej platnej vzorky
READER_ARENA_MAX_AGE_SEC = 600.0  # staršie arena polia sa ignorujú
READER_FILE_MAX_BYTES = 64 * 1024
READER_COUNT_FIELDS = ("fixtures", "markets", "selections", "vector_pairs",
                       "vector_fixtures", "allocated_blocks")
READER_ARENA_FIELDS = ("arena_count", "arena_used_bytes", "arena_bytes", "arena_at")

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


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
    """Konečné nezáporné číslo alebo None (nikdy vymyslená nula)."""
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


# === Append-only zápis =========================================================

def _append_line(path: Path, line: str, max_bytes: int) -> bool:
    """Atomický append jedného riadku; pri prekročení stropu alebo chybe disku False."""
    try:
        if path.exists() and path.stat().st_size > max_bytes:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        return True
    except OSError:
        return False


def append_sample(directory: str | Path, at: float,
                  available_mb: float | None,
                  units_mb: dict[str, float]) -> bool:
    """Jedna vzorka per-service RAM do dnešného raw súboru. Nikdy nevyhodí."""
    try:
        day = _day_stamp(at)
        rec: dict[str, Any] = {"at": float(at)}
        avail = _safe_num(available_mb, 1)
        if avail is not None:
            rec["available_mb"] = avail
        units = {str(k): _safe_num(v, 1) for k, v in units_mb.items()
                 if _safe_num(v, 1) is not None}
        if units:
            rec["units_mb"] = units
        if len(rec) == 1:
            return False     # nič zmysluplné na uloženie
        return _append_line(Path(directory) / f"raw-{day}.ndjson",
                            json.dumps(rec, separators=(",", ":")),
                            RAW_MAX_FILE_BYTES)
    except (OSError, ValueError, TypeError):
        return False


# === reader-memory.json ========================================================

def validate_reader_sample(body: Any, *, role: str, now: float,
                           active_main_pid: int | None) -> dict[str, Any] | None:
    """Validácia reader-memory.json podľa kontraktu.

    Vráti sanitizovaný záznam alebo None (neplatný/stale/zlý PID). Count polia
    môžu byť null (neznáme) – nikdy sa nekoerčujú na nulu. Arena polia sa
    akceptujú len z čerstvej vzorky.
    """
    if not isinstance(body, dict):
        return None
    if body.get("version") != 1:
        return None
    pid = body.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if active_main_pid is not None and pid != active_main_pid:
        return None     # PID nesedí s bežiacou jednotkou = stale súbor po reštarte
    at = body.get("at")
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    at_f = float(at)
    if not math.isfinite(at_f):
        return None
    if at_f > now + READER_MAX_FUTURE_SEC:
        return None     # v budúcnosti = neplatné
    if now - at_f > READER_MAX_AGE_SEC:
        return None     # staré = neplatné (nie nula!)
    out: dict[str, Any] = {"version": 1, "pid": pid, "at": at_f,
                           "role": role}
    for field in READER_COUNT_FIELDS:
        out[field] = _safe_int(body.get(field))   # null ostáva null
    arena: dict[str, Any] = {}
    arena_at = body.get("arena_at")
    arena_at_f = (float(arena_at) if isinstance(arena_at, (int, float))
                  and not isinstance(arena_at, bool) and math.isfinite(float(arena_at))
                  else None)
    arena_fresh = (arena_at_f is not None
                   and 0 <= now - arena_at_f <= READER_ARENA_MAX_AGE_SEC)
    for field in ("arena_count", "arena_used_bytes", "arena_bytes"):
        val = _safe_int(body.get(field))
        if val is not None and arena_fresh:
            arena[field] = val
    if arena_at_f is not None and arena_fresh:
        arena["arena_at"] = arena_at_f
    if arena:
        out["arena"] = arena
    return out


def read_reader_memory(state_dir: str | Path, role: str, *,
                       now: float, active_main_pid: int | None) -> dict[str, Any] | None:
    """Prečíta a validuje `<state_dir>/<role>/reader-memory.json`. Chýbajúci/
    poškodený/neplatný súbor = None, nikdy výnimka."""
    if role not in READER_ROLES:
        return None
    path = Path(state_dir) / role / "reader-memory.json"
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > READER_FILE_MAX_BYTES:
            return None
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return validate_reader_sample(body, role=role, now=now,
                                  active_main_pid=active_main_pid)


def append_reader_sample(directory: str | Path, sample: dict[str, Any] | None) -> bool:
    """Validovaný reader záznam do dnešného readers súboru (deduplikácia podľa
    role+at prebieha pri čítaní, tu len append)."""
    if not isinstance(sample, dict):
        return False
    try:
        at = float(sample.get("at") or 0)
        if at <= 0:
            return False
        day = _day_stamp(at)
        return _append_line(Path(directory) / f"readers-{day}.ndjson",
                            json.dumps(sample, separators=(",", ":")),
                            READERS_MAX_FILE_BYTES)
    except (OSError, ValueError, TypeError):
        return False


# === Retention a stropy ========================================================

def prune(directory: str | Path, *, now: float | None = None) -> dict[str, int]:
    """Zmaže súbory staršie než RETENTION_DAYS a pri prekročení TOTAL_MAX_BYTES
    aj najstaršie dni navyše. Vráti {removed_files, freed_bytes}. Nikdy nevyhodí."""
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
            if not p.is_file():
                continue
            m = re.match(r"(raw|readers)-(\d{4}-\d{2}-\d{2})\.ndjson$", p.name)
            if not m:
                continue
            day = _day_epoch(m.group(2))
            if day is None:
                continue
            entries.append((day, p))
        # 1) retention podľa veku dňa
        for day, p in entries:
            if day + 86400.0 < cutoff:
                try:
                    freed += p.stat().st_size
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        # 2) celkový strop – maž najstaršie dni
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


# === Čítanie a preagregácia ====================================================

def _iter_raw_samples(directory: Path, since: float,
                      until: float) -> list[dict[str, Any]]:
    """Všetky platné raw vzorky v okne [since, until] zo všetkých denných súborov.
    Poškodené riadky sa preskočia."""
    out: list[dict[str, Any]] = []
    try:
        if not directory.is_dir():
            return out
        for p in sorted(directory.glob("raw-*.ndjson")):
            m = re.match(r"raw-(\d{4}-\d{2}-\d{2})\.ndjson$", p.name)
            if not m:
                continue
            day = _day_epoch(m.group(1))
            if day is None or day > until or day + 86400.0 < since:
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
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
                out.append(rec)
    except OSError:
        pass
    out.sort(key=lambda r: float(r["at"]))
    return out


def _bucketize(samples: list[dict[str, Any]], *, since: float, until: float,
               bucket_sec: float, max_points: int) -> list[dict[str, Any]]:
    """Priemerné per-service MB + available_mb v pevných bucketoch. Prázdny
    bucket sa vynechá (medzera = reštart/výpadok, nie nula)."""
    buckets: dict[int, dict[str, Any]] = {}
    for rec in samples:
        at = float(rec["at"])
        idx = int((at - since) // bucket_sec)
        b = buckets.setdefault(idx, {"n": 0, "avail_sum": 0.0, "avail_n": 0,
                                     "units": {}})
        b["n"] += 1
        av = _safe_num(rec.get("available_mb"), 1)
        if av is not None:
            b["avail_sum"] += av
            b["avail_n"] += 1
        units = rec.get("units_mb")
        if isinstance(units, dict):
            for k, v in units.items():
                fv = _safe_num(v, 1)
                if fv is None:
                    continue
                agg = b["units"].setdefault(str(k), [0.0, 0])
                agg[0] += fv
                agg[1] += 1
    points: list[dict[str, Any]] = []
    for idx in sorted(buckets):
        b = buckets[idx]
        at = min(since + (idx + 0.5) * bucket_sec, until)
        point: dict[str, Any] = {"at": round(at, 1)}
        if b["avail_n"]:
            point["available_mb"] = round(b["avail_sum"] / b["avail_n"], 1)
        units_out = {k: round(v[0] / v[1], 1) for k, v in sorted(b["units"].items()) if v[1]}
        if units_out:
            point["units_mb"] = units_out
        points.append(point)
    # rovnomerne preriedi na max_points (zachovaj najnovšie)
    if len(points) > max_points:
        step = len(points) / max_points
        points = [points[min(len(points) - 1, int(i * step))] for i in range(max_points)]
    return points


def _detect_growth(samples: list[dict[str, Any]], *, now: float) -> list[dict[str, Any]]:
    """Udržaný rast per služba z durable dát; restart-aware (medzera preruší rad).
    Kľúč je len `unit` (nie PID) – durable história sleduje službu, nie proces."""
    series: dict[str, list[tuple[float, float]]] = {}
    for rec in samples:
        units = rec.get("units_mb")
        if not isinstance(units, dict):
            continue
        at = float(rec["at"])
        for k, v in units.items():
            fv = _safe_num(v, 1)
            if fv is not None:
                series.setdefault(str(k), []).append((at, fv))
    out: list[dict[str, Any]] = []
    for unit, points in series.items():
        points.sort()
        # rozdel na segmenty oddelené medzerou > GROWTH_MAX_GAP_SEC (reštart/výpadok)
        segments: list[list[tuple[float, float]]] = []
        current: list[tuple[float, float]] = []
        for pt in points:
            if current and pt[0] - current[-1][0] > GROWTH_MAX_GAP_SEC:
                segments.append(current)
                current = []
            current.append(pt)
        if current:
            segments.append(current)
        # vezmi len posledný segment (aktuálny beh služby)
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
        # posledný bod musí byť čerstvý (služba stále beží a rastie)
        if now - seg[-1][0] > GROWTH_MAX_GAP_SEC:
            continue
        out.append({"unit": unit, "from_mb": round(seg[0][1], 1),
                    "to_mb": round(seg[-1][1], 1), "since": round(seg[0][0], 1)})
    out.sort(key=lambda r: r["unit"])
    return out


def _reserve_status(samples: list[dict[str, Any]], *, now: float) -> dict[str, Any]:
    """Reserve = trend MemAvailable z durable histórie. Vráti level + detail."""
    avail = [(float(r["at"]), _safe_num(r.get("available_mb"), 1))
             for r in samples if _safe_num(r.get("available_mb"), 1) is not None]
    if not avail:
        return {"level": "unknown", "available_mb": None, "trend": None}
    avail.sort()
    latest_at, latest_mb = avail[-1]
    level = "ok"
    if latest_mb is not None:
        if latest_mb < RESERVE_CRITICAL_MB:
            level = "critical"
        elif latest_mb < RESERVE_WARN_MB:
            level = "warn"
    # trend: porovnaj s hodnotou ~1 h dozadu
    trend = "stable"
    target = latest_at - RESERVE_FALL_SEC
    past = [v for t, v in avail if t <= target and v is not None]
    if past and latest_mb is not None:
        drop = past[-1] - latest_mb
        if drop > RESERVE_FALL_MB:
            trend = "falling"
            if level == "ok":
                level = "warn"
        elif drop < -RESERVE_FALL_MB:
            trend = "rising"
    return {"level": level, "available_mb": latest_mb, "trend": trend,
            "at": round(latest_at, 1)}


def read_preaggregated(directory: str | Path, *, now: float) -> dict[str, Any]:
    """Ohraničený preagregovaný výstup pre status.json. Nikdy nevyhodí; pri
    chýbajúcom adresári vráti {"available": False}."""
    base = Path(directory)
    oldest = now - RANGES[-1][1]     # 24 h okno
    samples = _iter_raw_samples(base, oldest, now)
    if not samples:
        return {"available": False, "ranges": {}, "reserve": {"level": "unknown"},
                "growth": [], "oldest_at": None, "newest_at": None}
    ranges: dict[str, Any] = {}
    for key, span, bucket, max_pts in RANGES:
        since = now - span
        window = [r for r in samples if float(r["at"]) >= since]
        ranges[key] = _bucketize(window, since=since, until=now,
                                 bucket_sec=bucket, max_points=max_pts)
    return {
        "available": True,
        "ranges": ranges,
        "reserve": _reserve_status(samples, now=now),
        "growth": _detect_growth(samples, now=now),
        "oldest_at": round(float(samples[0]["at"]), 1),
        "newest_at": round(float(samples[-1]["at"]), 1),
    }


def read_reader_history(directory: str | Path, *, role: str, now: float,
                        since: float | None = None) -> list[dict[str, Any]]:
    """Deduplikované validné reader vzorky za okno (pre backend telemetry).
    Deduplikácia podľa (role, at) – rovnaká vzorka sa započíta raz."""
    since = since if since is not None else now - 86400.0
    base = Path(directory)
    seen: set[tuple[str, float]] = set()
    out: list[dict[str, Any]] = []
    try:
        if not base.is_dir():
            return out
        for p in sorted(base.glob("readers-*.ndjson")):
            m = re.match(r"readers-(\d{4}-\d{2}-\d{2})\.ndjson$", p.name)
            if not m:
                continue
            day = _day_epoch(m.group(1))
            if day is None or day > now or day + 86400.0 < since:
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("role") != role:
                    continue
                at = rec.get("at")
                if isinstance(at, bool) or not isinstance(at, (int, float)):
                    continue
                at_f = float(at)
                if not math.isfinite(at_f) or at_f < since or at_f > now:
                    continue
                key = (role, at_f)
                if key in seen:
                    continue
                seen.add(key)
                out.append(rec)
    except OSError:
        pass
    out.sort(key=lambda r: float(r["at"]))
    return out


# === Vysokúrovňový helper pre monitor ==========================================

class DurableRamHistory:
    """Zapuzdruje append + periodický rollup/prune + cache pre status.

    Monitor volá `record()` pri každom polle (lacný append) a `snapshot()`
    pri zostavovaní statusu (číta z cache, prepočet max raz za ROLLUP_CACHE_SEC).
    """

    def __init__(self, directory: str | Path, *, clock: Callable[[], float] = time.time):
        self.dir = Path(directory)
        self._clock = clock
        self._last_rollup_at = 0.0
        self._cache: dict[str, Any] | None = None
        self._cache_at = 0.0

    def record(self, at: float, available_mb: float | None,
               units_mb: dict[str, float]) -> None:
        append_sample(self.dir, at, available_mb, units_mb)
        # periodický prune + invalidácia cache (max raz za ROLLUP_SEC)
        if at - self._last_rollup_at >= ROLLUP_SEC:
            self._last_rollup_at = at
            prune(self.dir, now=at)
            self._cache = None

    def record_reader(self, sample: dict[str, Any] | None) -> None:
        if sample is not None:
            append_reader_sample(self.dir, sample)
            self._cache = None

    def snapshot(self, now: float) -> dict[str, Any]:
        if (self._cache is None
                or now - self._cache_at >= ROLLUP_CACHE_SEC):
            self._cache = read_preaggregated(self.dir, now=now)
            self._cache_at = now
        return self._cache
