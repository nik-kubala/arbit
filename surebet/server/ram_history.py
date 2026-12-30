"""Trvalá ohraničená 14-dňová história RAM na službu + reader counters (C14).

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

import fcntl
import json
import math
import os
import re
import stat
import time
from datetime import date, timedelta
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


def _day_bounds(stamp: str) -> tuple[float, float] | None:
    """Lokálne polnoci ohraničujú súbor aj počas 23- a 25-hodinového dňa."""
    try:
        tomorrow = date.fromisoformat(stamp) + timedelta(days=1)
    except (ValueError, OverflowError):
        return None
    start, end = _day_epoch(stamp), _day_epoch(tomorrow.isoformat())
    return None if start is None or end is None else (start, end)


def _safe_num(v: Any, ndigits: int = 1) -> float | None:
    """Konečné nezáporné číslo alebo None (nikdy vymyslená nula, nikdy NaN/inf)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    if not math.isfinite(f) or f < 0:
        return None
    return round(f, ndigits)


_MAX_SAFE_INT = 2**53 - 1   # JSON-bezpečný rozsah (double precision)


def _safe_int(v: Any) -> int | None:
    """Nezáporný int v JSON-bezpečnom rozsahu; huge ints/bool/float = None."""
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        return None
    if v > _MAX_SAFE_INT:
        return None     # huge int – mimo JSON-bezpečný rozsah
    return v


_MAX_JSON_DEPTH = 8       # strop vnorenia JSON – zabráni nested JSON bomb
_MAX_LINE_BYTES = 65536   # strop na jeden riadok NDJSON


def _json_loads_bounded(text: str) -> Any:
    """json.loads s depth limitom – nested JSON bomb sa odmietne."""
    try:
        result = json.loads(text)
    except (ValueError, RecursionError):
        return None
    # Kontrola hĺbky vnorenia
    depth = 0
    stack = [(result, 0)]
    while stack:
        obj, d = stack.pop()
        if d > _MAX_JSON_DEPTH:
            return None
        if isinstance(obj, dict):
            for v in obj.values():
                stack.append((v, d + 1))
        elif isinstance(obj, list):
            for v in obj:
                stack.append((v, d + 1))
    return result


# === Bezpečný append-only zápis (0600, O_NOFOLLOW, bytes PRED zápisom) ========

def _unterminated(fd: int, size: int) -> bool:
    return size > 0 and os.pread(fd, 1, size - 1) != b"\n"


def _torn_streams(directory: Path) -> set[str]:
    """Pri štarte skontroluj len posledný bajt najnovšieho súboru každého streamu."""
    latest: dict[str, Path] = {}
    try:
        for path in directory.iterdir():
            match = _STREAM_RE.fullmatch(path.name)
            if match:
                stream = match.group(1)
                if stream not in latest or path.name > latest[stream].name:
                    latest[stream] = path
    except OSError:
        return set()
    torn = set()
    for stream, path in latest.items():
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and _unterminated(fd, st.st_size):
                    torn.add(stream)
            finally:
                os.close(fd)
        except OSError:
            continue
    return torn


def _append_line(path: Path, line: str, max_bytes: int) -> bool:
    """Pridaj celý rámec. Po prerušení ďalší zápis oddelí fragment bez prepisu dát."""
    try:
        encoded = (line + "\n").encode("utf-8")
        if len(encoded) > min(_MAX_LINE_BYTES, max_bytes):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return False
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            # Kontrola konca, strop aj prípadné dopísanie patria pod ten istý zámok.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return False
            if _unterminated(fd, st.st_size):
                encoded = b"\n" + encoded
            if st.st_size + len(encoded) > max_bytes:
                return False
            written = os.write(fd, encoded)
            if 0 < written < len(encoded):
                # Jeden pokus dopísať zvyšok; monitor nesmie uviaznuť v slučke.
                written += os.write(fd, encoded[written:])
            return written == len(encoded)
        finally:
            os.close(fd)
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
    version = body.get("version")
    if isinstance(version, bool) or version != 1:
        return None     # bool True != 1 v JSON kontrakt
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
    """Prečíta a validuje `<state_dir>/<role>/reader-memory.json`. Bezpečne.
    lstat kontrola (žiadny symlink), bounded read, bounded JSON."""
    if role not in READER_ROLES:
        return None
    path = Path(state_dir) / role / "reader-memory.json"
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None     # symlink alebo iný typ – odmietni
        if st.st_size > READER_FILE_MAX_BYTES:
            return None
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read(READER_FILE_MAX_BYTES + 1)
        if len(raw) > READER_FILE_MAX_BYTES:
            return None
        body = _json_loads_bounded(raw)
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
            bounds = _day_bounds(m.group(2))
            if bounds is None:
                continue
            entries.append((bounds[1], p))
        for end, p in entries:
            if end < cutoff:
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
    Streamuje riadok po riadku – nepamätá si celý obsah.
    Ohraničené čítanie riadkov, bounded JSON, lstat kontrola symlinkov."""
    try:
        if not directory.is_dir():
            return
        for p in sorted(directory.glob(f"{prefix}-*.ndjson")):
            m = _STREAM_RE.match(p.name)
            if not m or m.group(1) != prefix:
                continue
            bounds = _day_bounds(m.group(2))
            if bounds is None or bounds[0] > until or bounds[1] < since:
                continue
            # lstat kontrola – nesleduj symlinky, len regulárne súbory
            try:
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode):
                    continue
            except OSError:
                continue
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if len(line) > _MAX_LINE_BYTES:
                            continue     # príliš dlhý riadok – preskoč
                        line = line.strip()
                        if not line:
                            continue
                        rec = _json_loads_bounded(line)
                        if rec is None or not isinstance(rec, dict):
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
    """Akumuluje hodnoty do pevných časových bucketa bez uloženia raw dát.
    idx sa clampuje na posledný platný bucket – vzorka presne na `until`
    nepadne do extra bucketu a nedojde k strate najnovšej vzorky."""

    def __init__(self, since: float, bucket_sec: float, until: float):
        self.since = since
        self.bucket_sec = bucket_sec
        self.until = until
        self.buckets: dict[int, dict[str, Any]] = {}
        # Počet platných bucketov a max index (inclusive end clamp)
        self._num_buckets = max(1, int((until - since) / bucket_sec))
        self._max_idx = self._num_buckets - 1

    def _idx(self, at: float) -> int:
        idx = int((at - self.since) // self.bucket_sec)
        # Clamp: vzorka na presne `until` (alebo mierne za) padne do posledného bucketu
        if idx > self._max_idx:
            idx = self._max_idx
        if idx < 0:
            idx = 0
        return idx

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


class _GrowthTracker:
    """Online akumulátor udržaného rastu per služba – O(1) pamäť na službu.

    Namiesto ukladania všetkých (at, mem) tuples sleduje len aktuálny
    kontinuálny beh: PID, štart, posledná hodnota, počty krokov.
    Reset pri zmene PID, medzere > GROWTH_MAX_GAP_SEC alebo ak chýba PID či MemoryCurrent.

    Evikcia: `evict_absent()` odstráni jednotky, ktoré už nie sú v zozname
    služieb – monitor sám nesmie leakovať mená zaniknutých jednotiek.
    Rebuild: `rebuild_from_stream()` pri 240 s rollupe obnoví stav z disku
    (posledných 24 h) – trendy prežijú reštart monitora.
    """

    def __init__(self) -> None:
        # unit -> {pid, start_at, start_mb, last_at, last_mb, ups, steps}
        self._runs: dict[str, dict[str, Any]] = {}

    def observe(self, unit: str, at: float, mem_mb: float | None, pid: int | None) -> None:
        """Spracuj vzorku rovnako pri zbere aj obnove z disku. Nula je platné meranie."""
        if mem_mb is None or pid is None or pid <= 0:
            self._runs.pop(unit, None)
            return
        run = self._runs.get(unit)
        if run is None or run["pid"] != pid or at - run["last_at"] > GROWTH_MAX_GAP_SEC:
            # Nový beh: iný PID, prvá vzorka alebo medzera
            self._runs[unit] = {"pid": pid, "start_at": at, "start_mb": mem_mb,
                                "last_at": at, "last_mb": mem_mb, "ups": 0, "steps": 0}
            return
        # Pokračovanie rovnakého behu
        if mem_mb > run["last_mb"]:
            run["ups"] += 1
        run["steps"] += 1
        run["last_at"] = at
        run["last_mb"] = mem_mb

    def evict_absent(self, active_units: set[str]) -> None:
        """Odstráň jednotky, ktoré už nie sú v zozname aktívnych služieb.
        Zabráni leakovaniu mien zaniknutých systemd jednotiek v pamäti."""
        absent = [u for u in self._runs if u not in active_units]
        for u in absent:
            del self._runs[u]

    def rebuild_from_stream(self, directory: Path, *, now: float,
                            active_units: set[str]) -> None:
        """Obnov tracker z disku – stream posledných 24 h svc dát.
        Volá sa raz za ROLLUP_CACHE_SEC (nie pri každom polle).
        Obnoví trendy po reštarte monitora; filtrované na aktívne jednotky."""
        self._runs.clear()
        since = now - 86400.0
        for rec in _stream_files(directory, "svc", since, now):
            at = float(rec["at"])
            units = rec.get("u")
            if not isinstance(units, dict):
                continue
            for name, vals in units.items():
                name = str(name)
                if name not in active_units:
                    continue
                if not isinstance(vals, list) or len(vals) < 3:
                    continue
                mem = _safe_num(vals[0], 1)
                pid = vals[2] if isinstance(vals[2], int) and not isinstance(vals[2], bool) and vals[2] > 0 else None
                self.observe(name, at, mem, pid)

    def growth(self, unit: str, now: float, live_pid: int | None) -> dict[str, Any] | None:
        """Vráti growth záznam ak aktuálny beh spĺňa kritériá A live_pid sedí.
        live_pid=None = nevieme overiť → growth sa nehlási (missing data ≠ growth)."""
        run = self._runs.get(unit)
        if run is None:
            return None
        # Filter voči live MainPID – starý PID po reštarte sa nehlási
        if live_pid is not None and run["pid"] != live_pid:
            return None
        if live_pid is None:
            return None     # bez live PID nevieme potvrdiť aktuálnosť
        if now - run["last_at"] > GROWTH_MAX_GAP_SEC:
            return None     # dáta sú staré – služba pravdepodobne nebeží
        span = run["last_at"] - run["start_at"]
        delta = run["last_mb"] - run["start_mb"]
        if span < GROWTH_MIN_SPAN_SEC or delta < GROWTH_MIN_DELTA_MB:
            return None
        if run["steps"] < 3:
            return None
        if run["ups"] / max(1, run["steps"]) < GROWTH_MIN_UP_RATIO:
            return None
        return {"unit": unit, "pid": run["pid"],
                "from_mb": round(run["start_mb"], 1),
                "to_mb": round(run["last_mb"], 1),
                "since": round(run["start_at"], 1)}

    def all_growth(self, now: float, live_pids: dict[str, int | None]) -> list[dict[str, Any]]:
        """Growth pre všetky služby filtrovaný voči live MainPID."""
        out = []
        for unit in sorted(self._runs):
            g = self.growth(unit, now, live_pids.get(unit))
            if g is not None:
                out.append(g)
        return out


def compute_reserve(available_mb: float | None, *, now: float,
                     trend: str | None = None,
                     trend_at: float | None = None) -> dict[str, Any]:
    """Reserve z AKTUÁLNEJ hodnoty MemAvailable – bez disk rescanu.
    Volá sa pri každom full statuse, takže reserve je vždy čerstvý.
    trend sa preberá z cache (počíta sa z histórie raz za ROLLUP_CACHE_SEC)."""
    if available_mb is None:
        return {"level": "unknown", "headroom_mb": None, "available_mb": None,
                "baseline_mb": RESERVE_BASELINE_MB, "trend": None, "at": None}
    av = _safe_num(available_mb, 1)
    if av is None:
        return {"level": "unknown", "headroom_mb": None, "available_mb": None,
                "baseline_mb": RESERVE_BASELINE_MB, "trend": None, "at": None}
    headroom = av - RESERVE_BASELINE_MB
    if headroom < 0:
        level = "critical"
    elif headroom < RESERVE_WARN_HEADROOM_MB:
        level = "warn"
    else:
        level = "ok"
    # Trend z cache – ak je falling a level je ok, povýš na warn
    effective_trend = trend if trend in ("stable", "falling", "rising") else None
    if effective_trend == "falling" and level == "ok":
        level = "warn"
    return {"level": level, "headroom_mb": round(headroom, 1),
            "available_mb": av, "baseline_mb": RESERVE_BASELINE_MB,
            "trend": effective_trend, "at": round(now, 1), "stale": False}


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


def read_preaggregated(directory: str | Path, *, now: float,
                       growth_tracker: _GrowthTracker | None = None,
                       live_pids: dict[str, int | None] | None = None) -> dict[str, Any]:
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

    # Growth z online trackera (nie zo streamu – O(1) pamäť), filtrovaný voči live PID
    growth_list = (growth_tracker.all_growth(now, live_pids or {})
                   if growth_tracker is not None else [])

    return {
        "available": True,
        "ranges": ranges,
        "reserve": _reserve_from_stream(base, now=now),
        "growth": growth_list,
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
    - `snapshot()` pri zostavovaní statusu (cache charts/trends, 240 s)
    - `refresh_reserve()` pri KAŽDOM full statuse – čerstvý reserve z aktuálnej
      hodnoty MemAvailable bez disk rescanu
    """

    def __init__(self, directory: str | Path, *, clock: Callable[[], float] = time.time):
        self.dir = Path(directory)
        self._clock = clock
        self._last_rollup_at = 0.0
        self._cache: dict[str, Any] | None = None
        self._cache_at = 0.0
        # Dedup reader zápisov: role -> (at, pid) posledného zapísaného
        self._last_reader: dict[str, tuple[float, int]] = {}
        # Online growth tracker – O(1) pamäť na službu, reset pri PID/gap
        self._growth = _GrowthTracker()
        # Posledný známy trend reserve (z cache) pre refresh_reserve
        self._last_trend: str | None = None
        # Medzi dvoma statusmi môže prebehnúť viac zápisov vrátane opravy.
        self._unreported = _torn_streams(self.dir)
        self._incomplete = {s: s in self._unreported for s in ("host", "svc", "rss", "readers")}

    def _mark_write(self, stream: str, ok: bool) -> None:
        """Zlyhanie sa musí objaviť aspoň v jednom statuse aj po rýchlej obnove."""
        if not ok:
            self._unreported.add(stream)
        elif self._incomplete[stream] and stream in ("host", "svc"):
            self._cache = None  # pri obnove zobraz aj prvú úspešnú vzorku
        self._incomplete[stream] = not ok

    def _maybe_rollup(self, at: float) -> None:
        if at - self._last_rollup_at >= ROLLUP_SEC:
            self._last_rollup_at = at
            prune(self.dir, now=at)
            self._cache = None

    def record_host(self, at: float, available_mb: float | None,
                    cpu_psi: float | None, mem_psi: float | None) -> None:
        ok = append_host(self.dir, at, available_mb, cpu_psi, mem_psi)
        self._mark_write("host", ok)
        self._maybe_rollup(at)

    def record_service(self, at: float,
                       units: dict[str, tuple[float | None, float | None, int | None]]) -> None:
        ok = append_service(self.dir, at, units)
        self._mark_write("svc", ok)
        # Evikcia zaniknutých jednotiek – monitor nesmie leakovať mená
        self._growth.evict_absent(set(units.keys()))
        # Online growth tracker – kŕmi sa pri každej service vzorke
        for name, (mem_mb, _anon_mb, pid) in units.items():
            mem = _safe_num(mem_mb, 1)
            self._growth.observe(str(name), float(at), mem, pid)
        self._maybe_rollup(at)

    def record_rss(self, at: float,
                   units: dict[str, tuple[float | None, float | None]]) -> None:
        ok = append_rss(self.dir, at, units)
        self._mark_write("rss", ok)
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
            return     # duplicita – nezapisuj
        ok = append_reader_sample(self.dir, sample)
        self._mark_write("readers", ok)
        if ok:
            self._last_reader[role] = key

    def snapshot(self, now: float,
                 live_pids: dict[str, int | None] | None = None) -> dict[str, Any]:
        """Cache pre charts/trends (240 s). Growth je z online trackera
        filtrovaný voči live MainPID. Reserve je z cache – pre čerstvý
        reserve použi refresh_reserve().

        Pri rollupe (240 s) sa growth tracker obnoví zo streamu posledných
        24 h – trendy prežijú reštart monitora, bez full rescanu per poll."""
        if self._cache is None or now - self._cache_at >= ROLLUP_CACHE_SEC:
            # Rebuild growth trackera z disku (len pri rollupe, nie per poll)
            active = set(live_pids.keys()) if live_pids else set()
            if active:
                self._growth.rebuild_from_stream(self.dir, now=now, active_units=active)
            self._cache = read_preaggregated(self.dir, now=now,
                                             growth_tracker=self._growth,
                                             live_pids=live_pids)
            self._cache_at = now
            # Zapamätaj trend pre refresh_reserve
            reserve = self._cache.get("reserve")
            if isinstance(reserve, dict):
                self._last_trend = reserve.get("trend")
        else:
            # Aj z cache aktualizuj growth voči live PID (môže sa zmeniť reštartom)
            if live_pids is not None:
                self._cache["growth"] = self._growth.all_growth(now, live_pids)
        # Pripoj bounded telemetry o incomplete streamoch
        if self._cache is not None:
            self._cache["incomplete"] = {s: failed or s in self._unreported
                                         for s, failed in self._incomplete.items()}
            self._unreported.clear()
        return self._cache

    def refresh_reserve(self, available_mb: float | None, *, now: float) -> dict[str, Any]:
        """Čerstvý reserve z AKTUÁLNEJ hodnoty MemAvailable – volá sa pri
        KAŽDOM full statuse. Trend sa preberá z cache (aktualizuje sa
        raz za ROLLUP_CACHE_SEC). Žiadny disk rescan."""
        return compute_reserve(available_mb, now=now, trend=self._last_trend)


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
