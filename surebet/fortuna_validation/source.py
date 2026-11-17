"""Lokálny diagnostický zdroj dát Fortuny pre dashboard validácie (offline HAR + ohraničený online beh).

- Offline: načíta **všetky** dostupné HAR snímky z `surebet/fortuna/fixtures/` (športy, turnaje, zápasy,
detaily, prehľady, WS rámce). Zachováva pôvodné časy zachytenia tam, kde ich HAR telá majú; historické
dáta sú čestne `stale`. Netvrdí, že ide o úplný vesmír Fortuny (pozri `catalog()["scope"]`).
- Online: **len explicitne spustený** beh (`run_online`) cez existujúce runtimes `PrematchEngine`/`FortunaLive`
  - jeden zdieľaný rozpočet požiadaviek a jeden zdieľaný rate limiter pre scraper aj nezávislé referencie,
  tvrdé stropy (rps ≤ 1, ≤ 200 požiadaviek, ≤ 20/10 vzoriek), trvalé zastavenie pri 403/429.
- Bez zápisov do produkcie: jediné zápisy idú do `storage` (predvolene mimo repa, v tempdir).

Bundle (`get`) obsahuje všetky surové trhy (`raw`) nezmenené; `normalization` je priama mapa
`market_id -> {normalized, keys, reason}` z existujúceho `normalize()` (normalizácia nikdy nefiltruje surové dáta).
"""
from __future__ import annotations

import copy
import gzip
import json
import logging
import re
import resource
import sys
import tempfile
import threading
import time
from collections import Counter, deque
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlsplit

from ..fortuna import api
from ..fortuna.api import BASE
from ..ingestion.transport.http import Result, percentiles
from ..fortuna.live import LIVE, FortunaLive, _default_ws_factory
from ..fortuna.model import Fixture, Market, Outcome, Participant, REST
from ..fortuna.normalize import KNOWN_UNMAPPED, Diagnostics, normalize
from ..fortuna.normalize import sport_name as scanner_sport_name
from ..fortuna.parse import Issues, parse_fixture, parse_markets, parse_sport, parse_tournament
from ..fortuna.prematch import DETAIL_PATH, PrematchConfig, PrematchEngine

log = logging.getLogger(__name__)

DEFAULT_STORAGE = Path(tempfile.gettempdir()) / "surebet-fortuna-validation"
FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fortuna" / "fixtures"

# Tvrdé stropy online behu (conservative; UI musí zobraziť presné limity pred LIVE potvrdením).
MAX_REQUESTS = 200
MAX_RPS = 1.0
MIN_RPS = 0.05
MAX_MATCHES = 20            # PREMATCH detaily
MAX_LIVE_MATCHES = 10       # LIVE odbery/snímky
DEFAULT_REFERENCE_RESERVE = 3
DEFAULT_LIVE_SECONDS = 30.0
MAX_LIVE_SECONDS = 120.0
PREMATCH_DEADLINE_SEC = 180.0
PREMATCH_DISCOVERY_SEC = 60.0
PREMATCH_STALE_SEC = 900.0
WS_STALE_FALLBACK = 25.0
CYCLE_STEP_SEC = 1.0
PROGRESS_SEC = 1.0
STALL_CYCLES = 3
LIVE_POLL_SEC = 0.25

STRUCTURE_ENDPOINTS = ("sports", "tournaments", "matches")
MARKET_ENDPOINTS = ("detail", "overview")


def _is_structure_endpoint(endpoint: str) -> bool:
    key = str(endpoint or "").lower()
    return key in STRUCTURE_ENDPOINTS or key.startswith("live-")


def _is_market_endpoint(endpoint: str) -> bool:
    return str(endpoint or "").lower() in MARKET_ENDPOINTS


def _memory_peak_bytes() -> int | None:
    """Špička RSS procesu (`ru_maxrss`; macOS ju dáva v bajtoch, Linux v KiB)."""
    try:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except Exception:  # noqa: BLE001
        return None
    if not peak:
        return None
    return int(peak if sys.platform == "darwin" else peak * 1024)


class OnlineBudget:
    """Zdieľaný rozpočet HTTP požiadaviek: scraper sa zastaví na `limit - reserve`, referencie môžu čerpať rezervu."""

    def __init__(self, max_requests: int, reserve: int = 0):
        self.limit = max(0, int(max_requests))
        self.reserve = max(0, min(int(reserve), self.limit))
        self.used = 0
        self._blocked: str | None = None
        self._lock = threading.Lock()

    @property
    def blocked(self) -> str | None:
        return self._blocked

    def block(self, reason: str) -> None:
        with self._lock:
            if self._blocked is None:
                self._blocked = str(reason)

    def remaining(self, reference: bool = False) -> int:
        left = self.limit - self.used
        return left if reference else max(0, left - self.reserve)

    def acquire(self, reference: bool = False) -> bool:
        with self._lock:
            if self._blocked is not None:
                return False
            floor = 0 if reference else self.reserve
            if self.limit - self.used <= floor:
                return False
            self.used += 1
            return True

    def as_dict(self) -> dict:
        with self._lock:
            return {"limit": self.limit, "reserve": self.reserve, "used": self.used,
                    "remaining": max(0, self.limit - self.used), "blocked": self._blocked}


class OnlineLimiter:
    """Jeden limiter pre scraper, WS info handshake aj referencie (žiadne dve požiadavky sa nepredbehnú)."""

    def __init__(self, requests_per_sec: float, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.interval = 1.0 / max(MIN_RPS, float(requests_per_sec))
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._last = 0.0
        self.waits: deque = deque(maxlen=256)

    def wait(self, key: str | None = None, interval: float | None = None) -> None:
        """Zdieľané čakanie; kompatibilné s hookom `FortunaHTTP(rate_wait=...)` aj s priamym volaním."""
        gap = max(self.interval, float(interval or 0.0))
        with self._lock:
            delay = self._last + gap - self._clock()
            if delay > 0:
                self._sleep(delay)
                self.waits.append(round(delay, 4))
            self._last = self._clock()


class RunTransport:
    """Stav jedného online behu: rozpočet, limiter, vzorky, telá odpovedí, dôkazové metriky.

    Žije aj po skončení `run_online` (rodič cezeň robí `reference_fetch`); zatvára ho `ValidationSource.close()`.
    """

    def __init__(self, *, run_id: str, max_requests: int, reserve: int, requests_per_sec: float,
                 stop: threading.Event, clock: Callable[[], float], sleep: Callable[[float], None],
                 sample_cap: int, structure_cap: int):
        self.run_id = run_id
        self.budget = OnlineBudget(max_requests, reserve)
        self.limiter = OnlineLimiter(requests_per_sec, clock, sleep)
        self.stop = stop
        self.clock = clock
        self.sample_cap = max(1, int(sample_cap))
        self.structure_cap = max(1, int(structure_cap))
        self.samples: set[str] = set()
        self.structure_requests = 0
        self.reference_requests = 0
        self.failures = 0
        self.retries = 0
        self.skipped_budget = 0
        self.skipped_sample = 0
        self.skipped_structure = 0
        self.blocked_reason: str | None = None
        self.blocked_status: int | None = None
        self.opened_at = clock()
        self.finished_at: float | None = None
        self.closed = False
        self.detail_bodies: dict[str, Any] = {}
        self.overview_bodies: dict[str, list] = {}
        self.request_log: dict[str, int] = {}
        self.target_errors: list[dict] = []
        self.ws_metrics: dict = {}
        self.http: Any = None
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._latencies: list[float] = []
        self._http_errors: Counter = Counter()
        self._failed_operations: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------ rozhodovanie
    def acquire(self, endpoint: str, reference: bool = False, path: str = "") -> str:
        """'ok' alebo dôvod odmietnutia (blocked/stopped/budget/sample/structure) – bez požiadavky."""
        if self.closed:
            return "blocked"
        if self.budget.blocked is not None:
            return "blocked"
        if self.stop is not None and self.stop.is_set():
            return "stopped"
        if not reference:
            fid = path.rstrip("/").split("/")[-2] if endpoint == "detail" and path else None
            if (_is_market_endpoint(endpoint) and len(self.samples) >= self.sample_cap
                    and fid not in self.samples):
                self.skipped_sample += 1
                return "sample"
            if _is_structure_endpoint(endpoint) and self.structure_requests >= self.structure_cap:
                self.skipped_structure += 1
                return "structure"
        if not self.budget.acquire(reference):
            self.skipped_budget += 1
            return "budget"
        with self._lock:
            self.request_log[endpoint] = self.request_log.get(endpoint, 0) + 1
            if endpoint == "reference":
                self.reference_requests += 1
            if _is_structure_endpoint(endpoint):
                self.structure_requests += 1
        return "ok"

    def _attempt(self, endpoint: str, path: str) -> None:
        if (endpoint, path) in self._failed_operations:
            self.retries += 1

    def note(self, endpoint: str, res: Result, path: str | None = None) -> None:
        """Zaeviduje výsledok skutočnej požiadavky (samples, telá odpovedí, blokácie, zlyhania)."""
        with self._lock:
            self._latencies.append(res.elapsed * 1000)
            if self.finished_at is not None:
                self.finished_at = max(self.finished_at, res.finished_at)
            if not res.ok:
                self._http_errors[str(res.status) if res.status is not None else res.error or "unknown"] += 1
            key = str(endpoint or "").lower()
            operation = (endpoint, path or "")
            if res.ok:
                self._failed_operations.discard(operation)
            elif res.error not in ("paused", "budget", "sample_limit"):
                self._failed_operations.add(operation)
            if res.ok:
                if key == "detail" and isinstance(res.data, list) and path:
                    fid = path.rstrip("/").split("/")[-2] if path.count("/") >= 2 else None
                    if fid:
                        self.samples.add(fid)
                        self.detail_bodies[fid] = res.data
                elif key == "overview" and isinstance(res.data, dict):
                    for fid, items in res.data.items():
                        if isinstance(items, list):
                            self.samples.add(fid)
                            self.overview_bodies[fid] = items
                return
            if res.status in (401, 403) or res.error == "blocked":
                self.blocked_status = res.status or 403
                self.blocked_reason = f"HTTP {self.blocked_status}"
                self.budget.block(self.blocked_reason)
                self.failures += 1
                return
            if res.status == 429:
                self.blocked_status = res.status or 429
                self.blocked_reason = f"HTTP {self.blocked_status}"
                self.budget.block(self.blocked_reason)
                self.failures += 1
                return
            if res.error in ("timeout", "connection", "server_error", "invalid_json", "too_large"):
                self.failures += 1
                return
            if res.error and res.error != "not_found":
                self.failures += 1

    def block_websocket(self, status: int) -> None:
        """Terminálne odmietnutie handshake platí aj pre následné REST referencie."""
        with self._lock:
            self.blocked_status = status
            self.blocked_reason = f"WebSocket HTTP {status}"
            self.budget.block(self.blocked_reason)
            self._http_errors[str(status)] += 1
            self.failures += 1

    # ------------------------------------------------------------------ dôkazy
    def as_dict(self) -> dict:
        with self._lock:
            log_copy = dict(self.request_log)
            log_copy["total"] = sum(self.request_log.values())
            elapsed = max(0.0, (self.finished_at or self.clock()) - self.opened_at)
            return {
                "run_id": self.run_id,
                "closed": self.closed,
                "blocked": self.blocked_reason,
                "requests": {"used": self.budget.used, "limit": self.budget.limit,
                             "remaining": self.budget.remaining(reference=True),
                             "reserve": self.budget.reserve, "reference_requests": self.reference_requests},
                "requests_per_sec_actual": None if elapsed <= 0 else round(self.budget.used / elapsed, 3),
                "failures": self.failures,
                "retries": self.retries,
                "samples": sorted(self.samples),
                "sample_cap": self.sample_cap,
                "structure_requests": self.structure_requests,
                "structure_cap": self.structure_cap,
                "skipped": {"budget": self.skipped_budget, "sample": self.skipped_sample,
                            "structure": self.skipped_structure},
                "request_log": log_copy,
                "latency_ms": percentiles(self._latencies),
                "http_errors": dict(self._http_errors),
                "limiter": {"interval": round(self.limiter.interval, 4), "waits": len(self.limiter.waits)},
                "target_errors": list(self.target_errors),
                "ws": dict(self.ws_metrics),
            }

    # ------------------------------------------------------------------ referencie
    def reference_fetch(self, fixture_id: str) -> Result | None:
        """Nezávislé GET detailu (rovnaký rozpočet a limiter ako scraper); None = nedostupné/zastavené."""
        fid = str(fixture_id or "").strip()
        if not fid:
            return None
        path = DETAIL_PATH.format(fid=fid)
        with self._send_lock:
            token = self.acquire("reference", reference=True)
            if token != "ok":
                return None
            self._attempt("reference", path)
            res = self._http_client().inner.get(path, None, endpoint="reference")
            self.note("reference", res, path)
            return res

    def info_fetch(self, url: str) -> Result | None:
        """SockJS info cez ten istý klient, limiter, rozpočet a terminálne HTTP pravidlá."""
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in (
                "ws-offer.ifortuna.sk", "localhost", "127.0.0.1"):
            raise ValueError("Nepovolený pôvod SockJS info")
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        with self._send_lock:
            if self.acquire("info") != "ok":
                now = self.clock()
                return Result(False, None, None, "stopped", 0.0, now, now)
            client = api.FortunaHTTP(
                base=f"{parsed.scheme}://{parsed.netloc}", lane="validation-info",
                min_interval=self.limiter.interval, timeout=5,
                session=self._http_client().session, clock=self.clock,
                rate_wait=self.limiter.wait, adaptive=False, max_in_flight=1)
            self._attempt("info", path)
            res = client.get(path, endpoint="info")
            self.note("info", res, path)
            return res

    def _http_client(self) -> "_TransportHTTP":
        if not isinstance(self.http, _TransportHTTP):
            raise RuntimeError("transport nemá HTTP klienta")
        return self.http


class _TransportHTTP:
    """Fasáda FortunaHTTP s rozpočtom/vzorkami; runtimes (PrematchEngine, FortunaLive) ju používajú bez zmien."""

    def __init__(self, transport: RunTransport, http: api.FortunaHTTP):
        self.transport = transport
        self.inner = http

    @property
    def total(self) -> int:
        return self.inner.total

    @property
    def lane(self) -> str:
        return getattr(self.inner, "lane", "validation")

    def paused(self) -> bool:
        t = self.transport
        if t.closed or t.budget.blocked is not None:
            return True
        if t.stop is not None and t.stop.is_set():
            return True
        if t.budget.remaining() <= 0:
            return True
        return self.inner.paused()

    def get(self, path: str, params: Any = None, endpoint: str = "other") -> Result:
        t = self.transport
        with t._send_lock:
            if endpoint == "overview" and isinstance(params, dict):
                ids = str(params.get("fixtureIds", "")).split(",")
                remaining = t.sample_cap - len(t.samples)
                allowed = []
                for fid in ids:
                    if fid in t.samples:
                        allowed.append(fid)
                    elif remaining > 0:
                        allowed.append(fid)
                        remaining -= 1
                params = {**params, "fixtureIds": ",".join(allowed)}
            token = t.acquire(endpoint, path=path)
            if token != "ok":
                now = t.clock()
                error = {"blocked": "blocked", "stopped": "paused", "budget": "budget",
                         "sample": "sample_limit", "structure": "budget"}.get(token, "budget")
                return Result(False, None, None, error, 0.0, now, now)
            t._attempt(endpoint, path)
            res = self.inner.get(path, params, endpoint)
            t.note(endpoint, res, path)
            return res

    def stats(self) -> dict:
        try:
            base = dict(self.inner.stats())
        except Exception:  # noqa: BLE001
            base = {}
        base["validation"] = self.transport.as_dict()
        return base

    @property
    def session(self):
        return getattr(self.inner, "session", None)


class ValidationSource:
    """Offline HAR katalóg + explicitne spúšťaný ohraničený online beh (zdieľaný rozpočet a limiter).

    `storage` je mimo repa (predvolene tempdir); zapisujú sa doň len referencie.
    """

    def __init__(self, storage: Path | None = None, *, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, session: Any = None,
                 ws_factory: Callable[[str], Any] | None = None,
                 live_factory: Callable[..., Any] | None = None):
        self.storage = Path(storage) if storage is not None else DEFAULT_STORAGE
        self._clock, self._sleep = clock, sleep
        self._session = session
        self._ws_factory = ws_factory
        self._live_factory = live_factory
        self._lock = threading.RLock()
        self._loaded = False
        self._closed = False
        self._records: dict[str, dict] = {}
        self._bundles: dict[str, dict] = {}
        self._summaries: list[dict] = []
        self._sports: dict[str, dict] = {}
        self._tournaments: dict[str, dict] = {}
        self._categories: dict[str, dict] = {}
        self._runs: list[dict] = []
        self._transport: RunTransport | None = None
        self._online_ids: set[str] = set()
        self._last_online_ids: list[str] = []
        self._run_seq = 0
        self._source_files: list[str] = []
        self._load_errors: list[str] = []
        self._ws_captures: list[dict] = []
        self._ws_evidence: dict[str, dict] = {}
        self._ws_metrics: dict | None = None
        self._live_runtime: Any = None

    # ------------------------------------------------------------------ offline načítanie
    def load_offline(self) -> None:
        """Načíta všetky dostupné HAR snapshoty; historické dáta sú `stale`, chýbajúce časy zostávajú None."""
        with self._lock:
            self._records, self._bundles, self._summaries = {}, {}, []
            self._sports, self._tournaments, self._categories = {}, {}, {}
            self._source_files, self._load_errors = [], []
            self._ws_captures, self._ws_evidence = [], {}
            self._online_ids, self._last_online_ids = set(), []
            self._ws_metrics = None
            self._loaded = True
            self._load_structure()
            self._load_fixtures_and_markets()
            self._refresh_all()

    def _read_optional(self, fname: str):
        path = FIXTURES_DIR / fname
        if not path.exists():
            gz = FIXTURES_DIR / (fname + ".gz")
            path = gz if gz.exists() else None
        if path is None:
            self._load_errors.append(f"chýba fixtures/{fname}")
            return None
        try:
            raw = path.read_bytes()
            if path.suffix == ".gz":
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, EOFError) as exc:
            self._load_errors.append(f"{path.name}: {exc}")
            return None
        if path.name not in self._source_files:
            self._source_files.append(path.name)
        return data

    def _load_structure(self) -> None:
        for fname in ("structure_sports_all.json", "live_sports.json"):
            data = self._read_optional(fname)
            if not isinstance(data, list):
                continue
            live_file = fname.startswith("live_")
            for item in data:
                sport = parse_sport(item)
                if sport is None:
                    continue
                entry = self._sports.setdefault(sport.id, {
                    "id": sport.id, "name": sport.name, "type": sport.type, "seo": sport.seo,
                    "fixtures_count_prematch": None, "fixtures_count_live": None,
                    "prematch": False, "live": False})
                if live_file:
                    entry["fixtures_count_live"] = sport.fixtures_count
                    entry["live"] = True
                else:
                    entry["fixtures_count_prematch"] = sport.fixtures_count
                    entry["prematch"] = True
                if not entry["name"] and sport.name:
                    entry["name"] = sport.name
        for fname in ("structure_sport_0w_tournaments.json", "live_sport_0w_tournaments.json"):
            data = self._read_optional(fname)
            if not isinstance(data, dict):
                continue
            live_file = fname.startswith("live_")
            for cat in data.get("categories") or []:
                if isinstance(cat, dict) and cat.get("id"):
                    self._categories[cat["id"]] = {"id": cat["id"], "sport_id": cat.get("sportId"),
                                                    "name": cat.get("name"), "seo": cat.get("seoName")}
            for item in data.get("tournaments") or []:
                tournament = parse_tournament(item)
                if tournament is None:
                    continue
                entry = self._tournaments.setdefault(tournament.id, self._tournament_entry(tournament))
                if live_file:
                    entry["live"] = True
        self._fixture_meta: dict[str, dict] = {}
        structure = self._read_optional("structure_tournament_matches.json")
        if isinstance(structure, dict):
            for _tid, body in structure.items():
                self._absorb_matches(body, live=False)
        live = self._read_optional("live_tournament_matches.json")
        if isinstance(live, dict):
            for _tid, body in (live.get("matches") or {}).items():
                self._absorb_matches(body, live=True)
            for tid in live.get("not_found") or []:
                entry = self._tournaments.setdefault(str(tid), {
                    "id": str(tid), "sport_id": None, "category_id": None, "name": None, "seo": None,
                    "declared_fixtures": None, "live": True, "matches_captured": False, "not_found": True})
                entry["not_found"] = True

    @staticmethod
    def _tournament_entry(tournament) -> dict:
        return {"id": tournament.id, "sport_id": tournament.sport_id, "category_id": tournament.category_id,
                "name": tournament.name, "seo": tournament.seo, "declared_fixtures": tournament.fixtures_count,
                "live": False, "matches_captured": False, "not_found": False}

    def _absorb_matches(self, body: Any, *, live: bool) -> None:
        if not isinstance(body, dict):
            return
        tournament = parse_tournament(body.get("tournament"))
        tid = tournament.id if tournament is not None else (body.get("tournament") or {}).get("id")
        if tid:
            entry = self._tournaments.setdefault(str(tid), {
                "id": str(tid), "sport_id": None, "category_id": None, "name": None, "seo": None,
                "declared_fixtures": None, "live": live, "matches_captured": False, "not_found": False})
            entry["matches_captured"] = True
            if live:
                entry["live"] = True
            if tournament is not None:
                entry["sport_id"] = tournament.sport_id or entry["sport_id"]
                entry["category_id"] = tournament.category_id or entry["category_id"]
                entry["name"] = tournament.name or entry["name"]
                entry["seo"] = tournament.seo or entry["seo"]
                if tournament.fixtures_count is not None:
                    entry["declared_fixtures"] = tournament.fixtures_count
        for item in body.get("fixtures") or []:
            fixture = parse_fixture(item, REST, 0.0)
            if fixture is not None and fixture.id:
                self._fixture_meta[fixture.id] = {"fixture": fixture, "from_structure": True, "live": live}

    def _load_fixtures_and_markets(self) -> None:
        meta = self._fixture_meta
        overview: dict[str, dict] = {}
        for fname in ("overview_prematch.json", "overview_live.json"):
            data = self._read_optional(fname)
            if isinstance(data, dict):
                for fid, items in data.items():
                    if isinstance(items, list) and fid not in overview:
                        overview[fid] = {"items": items, "file": fname}
        details = self._read_details()
        self._scan_ws()
        for fid in sorted(set(meta) | set(details) | set(overview) | set(self._ws_evidence)):
            self._build_offline_record(fid, meta.get(fid), details.get(fid), overview.get(fid))

    def _read_details(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for fname, fid in (("detail_1xn-022.json", "ufo:mtch:1xn-022"),
                           ("detail_1xn-027.json", "ufo:mtch:1xn-027"),
                           ("detail_1xn-014.json.gz", "ufo:mtch:1xn-014"),
                           ("detail_live_1xn-28z.json", "ufo:mtch:1xn-28z")):
            data = self._read_optional(fname)
            if isinstance(data, list):
                out[fid] = {"raw": data, "at": None, "file": fname, "captures": 1}
        multi = self._read_optional("detail_1xn-0bo.json")
        if isinstance(multi, dict):
            captures = [v for v in multi.values()
                        if isinstance(v, dict) and isinstance(v.get("body"), list)]
            if captures:
                last = max(captures, key=lambda v: v.get("t_resp") or 0.0)
                out["ufo:mtch:1xn-0bo"] = {"raw": last["body"], "at": last.get("t_resp"),
                                           "file": "detail_1xn-0bo.json", "captures": len(captures)}
        return out

    def _scan_ws(self) -> None:
        pattern = re.compile(r"destination:/topic/offer/sk/market[.]([A-Za-z0-9:._-]+)")
        for path in sorted(FIXTURES_DIR.glob("ws_*.jsonl")):
            frames = 0
            last = 0.0
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                self._load_errors.append(f"{path.name}: {exc}")
                continue
            for line in lines:
                if not line.strip():
                    continue
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                frames += 1
                t = float(frame.get("t") or 0.0)
                last = max(last, t)
                data = frame.get("data")
                if not isinstance(data, str):
                    continue
                for match in pattern.finditer(re.sub(r"\\+c", ":", data)):
                    fid = match.group(1)
                    ev = self._ws_evidence.setdefault(fid, {"frames": 0, "first": t, "last": t})
                    ev["frames"] += 1
                    ev["first"] = min(ev["first"], t)
                    ev["last"] = max(ev["last"], t)
            self._source_files.append(path.name)
            self._ws_captures.append({"file": path.name, "frames": frames, "last_frame_at": last or None})

    def _build_offline_record(self, fid: str, meta: dict | None, det: dict | None, ov: dict | None) -> None:
        if det is not None:
            markets, parser_issues = parse_markets(det["raw"], REST, "detail", det["at"] or 0.0, fixture_id=fid)
        elif ov is not None:
            markets, parser_issues = parse_markets(ov["items"], REST, "overview", 0.0, fixture_id=fid)
        else:
            markets, parser_issues = [], Issues()
        if meta is not None:
            fixture = meta["fixture"]
            if det is not None and det.get("at") and not fixture.received_at:
                fixture = replace(fixture, received_at=det["at"])
        else:
            fixture = self._unknown_fixture(fid, self._kind_from_markets(markets), (det or {}).get("at") or 0.0)
        channels = {"detail": det is not None, "overview": ov is not None,
                    "detail_markets": len(markets) if det is not None else 0,
                    "detail_outcomes": sum(len(m.outcomes) for m in markets) if det is not None else 0,
                    "overview_markets": 0, "overview_outcomes": 0,
                    "from_structure": meta is not None}
        if ov is not None:
            ov_markets, _issues = parse_markets(ov["items"], REST, "overview", 0.0, fixture_id=fid)
            channels["overview_markets"] = len(ov_markets)
            channels["overview_outcomes"] = sum(len(m.outcomes) for m in ov_markets)
        ws_ev = self._ws_evidence.get(fid)
        notes: list[str] = []
        if meta is None:
            notes.append("absent_from_structure: meno/šport/liga neznáme (HAR telo bez štruktúry)")
        if det is not None and det.get("at") is None:
            notes.append("capture_time_unknown: HAR extrakcia neuložila čas odpovede")
        if det is not None and det.get("captures", 1) > 1:
            notes.append(f"{det['file']}: {det['captures']} zachytení, použité posledné t_resp={det.get('at')}")
        if ov is not None and det is None:
            notes.append("overview_only: úplný detail chýba -> complete_detail=False")
        if det is None and ov is None:
            notes.append("no_market_snapshot: zápas objavený bez zachytených trhov")
        if ws_ev:
            notes.append(f"ws_frames={ws_ev['frames']} (posledný rám {ws_ev['last']})")
        norm, diag = self._normalization(fixture, tuple(markets))
        markets_json = [asdict(m) for m in markets]
        record = {
            "fixture": fixture, "sport_name": self._sport_name_for(fixture),
            "league": self._league_for(fixture),
            "category_name": self._categories.get(fixture.category_id or "", {}).get("name"),
            "markets_json": markets_json, "market_count": len(markets_json),
            "outcome_count": sum(len(m.outcomes) for m in markets),
            "raw": det["raw"] if det is not None else (ov["items"] if ov is not None else None),
            "raw_source": "detail" if det is not None else ("overview" if ov is not None else None),
            "detail_at": (det or {}).get("at"), "overview_at": None,
            "ws_at": ws_ev["last"] if ws_ev else None,
            "source": "HAR", "complete_detail": det is not None, "stale": True,
            "stale_reason": "historická HAR snímka (offline)",
            "online": False, "run_id": None, "captured_at": None,
            "channels": channels, "notes": notes,
            "parser_issues": parser_issues.as_dict(),
            "normalization": norm, "normalization_diagnostics": diag,
        }
        self._records[fid] = record

    @staticmethod
    def _kind_from_markets(markets: Iterable) -> str:
        kinds = {m.kind for m in markets if m.kind}
        return LIVE if kinds == {LIVE} else "PREMATCH"

    @staticmethod
    def _fixture_is_unknown(fixture: Fixture) -> bool:
        return not fixture.name and not fixture.participants

    @staticmethod
    def _unknown_fixture(fid: str, kind: str, received_at: float = 0.0) -> Fixture:
        return Fixture(id=fid, sport_id=None, category_id=None, tournament_id=None, kind=kind,
                       name="", participants=(), start_ms=None, status=None, has_markets=None,
                       total_market_count=None, sport_seo=None, category_seo=None, tournament_seo=None,
                       seo=None, features=(), market_type_ids=(), sportradar_ids=(),
                       received_at=float(received_at or 0.0), source=REST,
                       extra={"validation_note": "absent_from_structure"})

    def _sport_name_for(self, fixture: Fixture) -> str | None:
        sid = fixture.sport_id
        if not sid:
            return None
        sport = self._sports.get(sid)
        if sport is not None and sport.get("name"):
            return sport["name"]
        return scanner_sport_name(sid, fixture.sport_seo)

    def _league_for(self, fixture: Fixture) -> str | None:
        tid = fixture.tournament_id
        if tid and tid in self._tournaments:
            names = [self._tournaments[tid].get("name"), fixture.tournament_seo]
            for name in names:
                if name:
                    return name
        return None

    @staticmethod
    def _normalization(fixture: Fixture, markets: Sequence) -> tuple[dict, dict]:
        diag = Diagnostics()
        result = normalize(fixture, markets, diag)
        info: dict[str, dict] = {}
        for key, sides in result.items():
            for _side, (_odds, market, _oid) in sides.items():
                entry = info.get(market.id)
                if entry is None:
                    entry = info[market.id] = {"normalized": True, "keys": [], "reason": None}
                if key not in entry["keys"]:
                    entry["keys"].append(key)
        conflicts: set[str] = set()
        rejected: dict[str, set] = {}
        for (mtid, reason), _n in diag.rejected.items():
            if reason.startswith("konflikt dvoch trhov pre "):
                conflicts.add(reason.split("pre ", 1)[-1])
            else:
                rejected.setdefault(mtid, set()).add(reason)
        for market in markets:
            if market.id in info:
                continue
            if market.fixture_id != fixture.id:
                reason = "trh iného zápasu"
            elif conflicts and (keys := conflicts.intersection(normalize(fixture, (market,)))):
                reason = "konflikt dvoch trhov: " + ", ".join(sorted(keys))
            elif market.specifiers is not None or market.variant not in (None, "STANDARD"):
                reason = "neznáme specifiers/variant"
            else:
                reasons = rejected.get(market.market_type_id or "")
                if reasons and len(reasons) == 1:
                    reason = next(iter(reasons))
                elif reasons:
                    reason = "viac dôvodov – pozri diagnostics"
                else:
                    reason = (diag.reasons.get((fixture.sport_id, market.market_type_id))
                              or KNOWN_UNMAPPED.get(market.market_type_id or "")
                              or "typ trhu nie je overený")
            info[market.id] = {"normalized": False, "keys": [], "reason": reason}
        for entry in info.values():
            entry["keys"].sort()
        return info, diag.as_dict()

    # ------------------------------------------------------------------ verejné API
    def matches(self) -> list[dict]:
        with self._lock:
            self._expire_snapshots()
            return copy.deepcopy(self._summaries)

    def get(self, fixture_id: str) -> dict | None:
        fid = str(fixture_id or "")
        with self._lock:
            self._expire_snapshots()
            bundle = self._bundles.get(fid)
            return copy.deepcopy(bundle) if bundle is not None else None

    @property
    def transport(self) -> RunTransport | None:
        return self._transport

    def runs(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._runs)

    def reference_fetch(self, fixture_id: str, stop: threading.Event | None = None) -> Result | None:
        """Nezávislé REST GET detailu cez ten istý rozpočet/limiter ako scraper (počíta sa do max_requests)."""
        if self._closed:
            return None
        if stop is not None and stop.is_set():
            return None
        transport = self._transport
        if transport is None or transport.closed:
            return None
        return transport.reference_fetch(fixture_id)

    def close(self) -> None:
        """Zastaví LIVE runtime (ak beží), zavrie transport/session; držané dáta a referencie zostávajú."""
        try:
            self.finish_online()
        except Exception:  # noqa: BLE001
            log.debug("Fortuna validation: finish_online pri close() zlyhal", exc_info=True)
        with self._lock:
            self._closed = True
            transport = self._transport
        if transport is not None:
            self._close_transport(transport)

    def finish_online(self) -> None:
        """Ukončí LIVE runtime po porovnaní referencií: WS DISCONNECTED, aktuálne bundly označí stale.

        Transport ani dáta sa nezatvárajú (rodič ich môže ešte čítať v `metrics()`). Idempotentné.
        """
        with self._lock:
            live = self._live_runtime
            self._live_runtime = None
        if live is None:
            return
        self._stop_live_runtime(live)

    @staticmethod
    def _close_transport(transport: RunTransport) -> None:
        transport.closed = True
        http = transport.http if isinstance(transport.http, _TransportHTTP) else None
        session = getattr(http, "session", None) if http is not None else None
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ katalóg a metriky
    def _expire_snapshots(self, *, include_live: bool = True) -> None:
        """STÁLE sa neobnoví bez nových dát; čerstvý snapshot však starne aj medzi pollingmi."""
        now = self._clock()
        for fid, record in self._records.items():
            if record["stale"] or not record["online"]:
                continue
            live = record["fixture"].kind == LIVE
            if live and not include_live:
                continue
            anchor = (record["ws_at"] or record["detail_at"]) if live else record["detail_at"]
            limit = WS_STALE_FALLBACK if live else PREMATCH_STALE_SEC
            if anchor is None or now - anchor > limit or anchor > now + 3:
                record["stale"] = True
                record["stale_reason"] = "uplynulo okno čerstvosti alebo čas snímky nie je dôveryhodný"
                self._rebuild(fid)

    def _refresh_all(self) -> None:
        self._bundles, self._summaries = {}, []
        for fid in sorted(self._records):
            self._rebuild(fid)

    def _rebuild(self, fid: str) -> None:
        record = self._records.get(fid)
        if record is None:
            return
        self._bundles[fid] = self._bundle_for(fid, record)
        self._summaries = sorted((self._summary_for(key, rec) for key, rec in self._records.items()),
                                 key=lambda s: (s["start_ms"] is None, s["start_ms"] or 0, s["id"]))

    def _bundle_for(self, fid: str, record: dict) -> dict:
        fixture = record["fixture"]
        return {
            "id": fid, "fixture": asdict(fixture),
            "sport_name": record["sport_name"], "league": record["league"],
            "category_name": record["category_name"], "link": fixture.link,
            "markets": record["markets_json"], "raw": record["raw"],
            "issues": {"parser": record["parser_issues"], "notes": list(record["notes"]),
                       "raw_source": record["raw_source"], "channels": dict(record["channels"]),
                       "capture_times": {"detail": record["detail_at"] is not None,
                                         "overview": record["overview_at"] is not None,
                                         "ws": record["ws_at"] is not None},
                       "stale_reason": record.get("stale_reason")},
            "detail_at": record["detail_at"], "overview_at": record["overview_at"],
            "ws_at": record["ws_at"], "source": record["source"],
            "complete_detail": record["complete_detail"], "stale": record["stale"],
            "reference_raw": record["raw"] if record["source"] == "HAR" else None,
            "reference_at": (record["detail_at"] or record["overview_at"]) if record["source"] == "HAR" else record.get("reference_at"),
            "reference_source": "LOCAL_HAR" if record["source"] == "HAR" and record["raw"] is not None else record.get("reference_source"),
            "online": record["online"], "run_id": record["run_id"],
            "captured_at": record["captured_at"],
            "normalization": record["normalization"] or {},
            "normalization_diagnostics": record["normalization_diagnostics"] or {},
        }

    def _summary_for(self, fid: str, record: dict) -> dict:
        fixture = record["fixture"]
        start_ms = fixture.start_ms
        home = next((p.name for p in fixture.participants if p.type == "HOME"), None)
        away = next((p.name for p in fixture.participants if p.type == "AWAY"), None)
        return {"id": fid, "fixture": asdict(fixture), "sport_name": record["sport_name"],
                "league": record["league"], "category_name": record["category_name"],
                "link": fixture.link, "market_count": record["market_count"],
                "outcome_count": record["outcome_count"], "kind": fixture.kind,
                "live": fixture.kind == LIVE, "name": fixture.name, "home": home, "away": away,
                "start_ms": start_ms, "status": fixture.status, "source": record["source"],
                "stale": record["stale"], "complete_detail": record["complete_detail"],
                "online": record["online"], "run_id": record["run_id"],
                "detail_at": record["detail_at"], "overview_at": record["overview_at"],
                "reference_source": "LOCAL_HAR" if record["source"] == "HAR" and record["raw"] is not None else record.get("reference_source"),
                "reference_at": (record["detail_at"] or record["overview_at"]) if record["source"] == "HAR" else record.get("reference_at"),
                "ws_at": record["ws_at"]}

    def catalog(self) -> dict:
        with self._lock:
            sports = []
            for sid, sport in sorted(self._sports.items()):
                records = [r for r in self._records.values() if r["fixture"].sport_id == sid]
                sports.append({"id": sport["id"], "name": sport["name"], "type": sport["type"],
                               "seo": sport["seo"],
                               "fixtures_count_prematch": sport["fixtures_count_prematch"],
                               "fixtures_count_live": sport["fixtures_count_live"],
                               "prematch": sport["prematch"], "live": sport["live"],
                               "recorded_fixtures": len(records),
                               "fixtures_with_markets": sum(1 for r in records if r["market_count"]),
                               "markets": sum(r["market_count"] for r in records)})
            tournaments = []
            for tid, tournament in sorted(self._tournaments.items()):
                records = [r for r in self._records.values() if r["fixture"].tournament_id == tid]
                evidence = []
                if tournament["declared_fixtures"] is not None:
                    evidence.append("declared_in_tournament_list")
                if tournament["matches_captured"]:
                    evidence.append("matches_captured")
                if tournament["not_found"]:
                    evidence.append("live_matches_not_found")
                if tournament["matches_captured"] and tournament["not_found"]:
                    evidence.append("temporal_conflict: starší listing zachovaný, neskorší live request NOT_FOUND")
                tournaments.append({"id": tournament["id"], "sport_id": tournament["sport_id"],
                                    "category_id": tournament["category_id"], "name": tournament["name"],
                                    "seo": tournament["seo"],
                                    "declared_fixtures": tournament["declared_fixtures"],
                                    "live": tournament["live"],
                                    "matches_captured": tournament["matches_captured"],
                                    "not_found": tournament["not_found"],
                                    "recorded_fixtures": len(records),
                                    "markets": sum(r["market_count"] for r in records),
                                    "evidence": evidence})
            totals = {"sports": len(sports), "categories": len(self._categories),
                      "tournaments": len(tournaments), "fixtures": len(self._records),
                      "markets": sum(r["market_count"] for r in self._records.values()),
                      "outcomes": sum(r["outcome_count"] for r in self._records.values()),
                      "fixtures_without_sport": sum(1 for r in self._records.values()
                                                    if r["fixture"].sport_id is None)}
            return {"generated_at": self._clock(), "storage": str(self.storage),
                    "source_files": list(self._source_files), "load_errors": list(self._load_errors),
                    "sports": sports,
                    "categories": [dict(self._categories[key]) for key in sorted(self._categories)],
                    "tournaments": tournaments, "totals": totals, "scope": self._scope()}

    def _scope(self) -> dict:
        return {"complete_universe": False,
                "note": ("bounded observed scope: HAR extrakcia z assets/*.har (hokej, 12. 11. 2026) – "
                         "netvrdí úplný vesmír Fortuny; športy bez zachytených zápasov majú 0 záznamov"),
                "captured_at": "2026-11-12 (HAR; obsah bez hlavičiek, cookies a tokenov)",
                "files": list(self._source_files),
                "limitations": ["zachytané sú len športy/turnaje/zápasy prítomné v HAR, nie celá ponuka",
                                "väčšina HAR telies nemá čas zachytenia (detail_at/overview_at None)",
                                "WS dáta pokrývajú len session z HAR (1 zápas)",
                                "online behy sú ohraničené vzorky, nie úplné objavenie ponuky"]}

    def _offline_ws_metrics(self) -> dict:
        frames = sum(c["frames"] for c in self._ws_captures)
        last = max((c["last_frame_at"] or 0.0) for c in self._ws_captures) if self._ws_captures else 0.0
        return {"state": None, "stale": True, "frames": frames, "fixtures": len(self._ws_evidence),
                "tracked": 0, "messages_per_minute": None, "reconnects": None,
                "sessions": len(self._ws_captures), "last_frame_at": last or None}

    def _run_metrics(self) -> dict | None:
        if not self._runs:
            return None
        report = copy.deepcopy(self._runs[-1])
        transport = self._transport
        if transport is not None:
            live = transport.as_dict()
            report["requests"].update({"used": live["requests"]["used"],
                                       "remaining": live["requests"]["remaining"],
                                       "reference_requests": live["requests"]["reference_requests"]})
            report["requests_per_sec_actual"] = live["requests_per_sec_actual"]
            report["failures"] = live["failures"]
            report["retries"] = live["retries"]
            report["blocked_reason"] = live["blocked"] or report.get("blocked_reason")
            report["ws"] = live["ws"]
        return report

    def metrics(self) -> dict:
        with self._lock:
            self._expire_snapshots()
            records = list(self._records.values())
            coverage = {
                "discovery": {
                    "sports": len(self._sports),
                    "sports_live": sum(1 for s in self._sports.values() if s["live"]),
                    "categories": len(self._categories),
                    "tournaments": len(self._tournaments),
                    "tournaments_with_matches": sum(1 for t in self._tournaments.values()
                                                    if t["matches_captured"]),
                    "fixtures": len(records),
                    "fixtures_from_structure": sum(1 for r in records
                                                   if r["channels"].get("from_structure")),
                    "fixtures_from_details_only": sum(1 for r in records
                                                      if not r["channels"].get("from_structure")),
                    "sports_without_recorded_fixtures": sum(
                        1 for sid in self._sports
                        if not any(r["fixture"].sport_id == sid for r in records)),
                },
                "overview": {"fixtures": sum(1 for r in records if r["channels"].get("overview")),
                             "markets": sum(r["channels"].get("overview_markets", 0) for r in records),
                             "outcomes": sum(r["channels"].get("overview_outcomes", 0) for r in records)},
                "full": {"fixtures": sum(1 for r in records if r["complete_detail"]),
                         "markets": sum(r["channels"].get("detail_markets", 0) for r in records
                                        if r["complete_detail"]),
                         "outcomes": sum(r["channels"].get("detail_outcomes", 0) for r in records
                                         if r["complete_detail"])},
                "fresh": {"fixtures": len(records),
                          "stale": sum(1 for r in records if r["stale"]),
                          "known_timestamp": sum(1 for r in records if (r["detail_at"] is not None
                                                                        or r["overview_at"] is not None
                                                                        or r["ws_at"] is not None)),
                          "unknown_timestamp": sum(1 for r in records if (r["detail_at"] is None
                                                                          and r["overview_at"] is None
                                                                          and r["ws_at"] is None))},
            }
            ws = dict(self._ws_metrics) if self._ws_metrics else self._offline_ws_metrics()
            now = self._clock()
            ages = [now - anchor for r in records
                    if (anchor := (r["ws_at"] or r["detail_at"] or r["overview_at"])) is not None and anchor <= now]
            denominator = len(records)
            def rate(numerator):
                return {"numerator": numerator, "denominator": denominator,
                        "percent": round(100 * numerator / denominator, 2) if denominator else None,
                        "scope": "iba objavené záznamy, nie celá aktuálna ponuka"}
            rates = {
                "discovery_coverage": {"numerator": denominator, "denominator": None, "percent": None,
                                       "scope": "úplný nezávislý katalóg nie je k dispozícii"},
                "overview_coverage": rate(coverage["overview"]["fixtures"]),
                "full_detail_coverage": rate(coverage["full"]["fixtures"]),
                "fresh_detail_coverage": rate(sum(r["complete_detail"] and not r["stale"] for r in records)),
            }
            transport = self._transport
            elapsed = (max(0, (transport.finished_at or now) - transport.opened_at)
                       if transport is not None else 0)
            growth = len(transport.samples) * 60 / elapsed if elapsed > 0 else None
            connection = {
                "rest": ("BLOCKED" if transport and transport.blocked_reason else
                         "IDLE" if transport else "OFFLINE"),
                "ws": ws.get("state") or "OFFLINE",
                "message": transport.blocked_reason if transport and transport.blocked_reason else
                           "HTTP iba počas explicitného behu; snímky po behu zostávajú viditeľné.",
            }
            return {"generated_at": self._clock(), "loaded": self._loaded,
                    "storage": str(self.storage), "fixtures": len(records),
                    "markets": sum(r["market_count"] for r in records),
                    "outcomes": sum(r["outcome_count"] for r in records),
                    "coverage": coverage, "ws": ws, "run": self._run_metrics(),
                    "coverage_rates": rates, "data_age_sec": percentiles(ages),
                    "coverage_growth_per_min": growth, "connection": connection,
                    "http": self._transport.as_dict() if self._transport is not None else None,
                    "offline_ws": self._offline_ws_metrics(),
                    "online_fixture_ids": sorted(self._online_ids),
                    "last_online_ids": list(self._last_online_ids),
                    "reference_requests": self._transport.reference_requests if self._transport else 0,
                    "memory_peak_bytes": _memory_peak_bytes(), "scope": self._scope()}

    # ------------------------------------------------------------------ online beh
    def run_online(self, *, max_matches: int = 5, max_requests: int = 100, requests_per_sec: float = 1.0,
                   stop: threading.Event | None = None, progress: Callable[[dict], None] | None = None,
                   fixture_ids: Sequence[str] | None = None, live: bool = False,
                   sports: Sequence[str] = (), tournaments: Sequence[str] = (),
                   reference_reserve: int | None = None, live_seconds: float | None = None,
                   overview_batching: bool = False) -> None:
        """Ohraničený online beh; LIVE runtime dobehne až cez finish_online po nezávislej referencii.

        `progress` dostáva dict s `http_requests`, `requests_per_sec_actual`, `failures`, `retries`,
        `message` (+ fáza, vzorky, WS stav). `sports` prázdne = všetky objavené športy (žiadny whitelist).
        """
        if self._closed:
            raise RuntimeError("ValidationSource je zatvorený")
        stop = stop if isinstance(stop, threading.Event) else threading.Event()
        if not self._loaded:
            self.load_offline()
        self.finish_online()          # predošlý LIVE runtime nesmie bežať popri novom behu
        previous = self._transport
        if previous is not None and not previous.closed:
            self._close_transport(previous)
        cap = MAX_LIVE_MATCHES if live else MAX_MATCHES
        max_matches = max(1, min(int(max_matches), cap))
        max_requests = max(1, min(int(max_requests), MAX_REQUESTS))
        rps = float(requests_per_sec or 0.0)
        rps = MAX_RPS if rps <= 0 else max(MIN_RPS, min(rps, MAX_RPS))
        reserve = DEFAULT_REFERENCE_RESERVE if reference_reserve is None else int(reference_reserve)
        reserve = max(0, min(reserve, max_matches, max_requests - 1))
        live_seconds = (None if not live
                        else max(1.0, min(float(live_seconds or DEFAULT_LIVE_SECONDS), MAX_LIVE_SECONDS)))
        scrape_budget = max(0, max_requests - reserve)
        structure_cap = max(4, scrape_budget // 2 + max_matches)
        self._run_seq += 1
        transport = RunTransport(run_id=f"run-{int(self._clock() * 1000)}-{self._run_seq}",
                                 max_requests=max_requests, reserve=reserve, requests_per_sec=rps, stop=stop,
                                 clock=self._clock, sleep=self._sleep, sample_cap=max_matches,
                                 structure_cap=structure_cap)
        started = self._clock()
        limits = {"max_matches": max_matches, "max_requests": max_requests, "requests_per_sec": rps,
                  "reference_reserve": reserve, "live_seconds": live_seconds}
        targets = [str(x) for x in (fixture_ids or []) if str(x)]
        with self._lock:
            self._transport = transport
        self._publish(progress, phase="start", message="online beh spustený")
        reason = "completed"
        report: dict = {}
        try:
            if live:
                reason = self._run_live(transport, limits, stop, progress)
            elif targets and not overview_batching:
                reason = self._run_prematch_direct(transport, limits, stop, progress, targets)
            else:
                reason = self._run_prematch(transport, limits, stop, progress, sports, tournaments,
                                           overview_batching=overview_batching)
        except Exception:  # noqa: BLE001
            log.exception("Fortuna validation: online beh zlyhal")
            reason = "error"
        finally:
            transport.finished_at = self._clock()
            if live:
                captured = sorted(fid for fid, rec in self._records.items()
                                  if rec["run_id"] == transport.run_id and rec["online"])
            else:
                captured = sorted(transport.samples)
            with self._lock:
                self._online_ids.update(captured)
                self._last_online_ids = list(captured)
                report = {
                    "id": transport.run_id, "mode": "LIVE" if live else "PREMATCH",
                    "started_at": started, "finished_at": transport.finished_at,
                    "duration": round(max(0.0, transport.finished_at - started), 3),
                    "stop_reason": self._reason(transport, stop, reason), "limits": dict(limits),
                    "requests": {"used": transport.budget.used, "limit": transport.budget.limit,
                                 "remaining": transport.budget.remaining(reference=True),
                                 "reference_reserve": transport.budget.reserve,
                                 "reference_requests": transport.reference_requests},
                    "samples": len(transport.samples), "sample_fixture_ids": sorted(transport.samples),
                    "captured_fixture_ids": list(captured),
                    "fixtures_discovered": int(getattr(transport, "discovered", 0) or 0),
                    "target_errors": list(transport.target_errors),
                    "blocked_reason": transport.blocked_reason,
                    "failures": transport.failures, "retries": transport.retries,
                    "live_runtime": ("RUNNING" if (live and self._live_runtime is not None)
                                     else ("DISCONNECTED" if live else None)),
                }
                self._runs.append(report)
        self._publish(progress, phase="finish", message=report.get("stop_reason"))

    @staticmethod
    def _reason(transport: RunTransport, stop: threading.Event, base: str) -> str:
        if transport.budget.blocked is not None:
            status = transport.blocked_status
            if status == 403:
                return "blocked_403"
            if status == 429:
                return "rate_limited_429"
            return f"blocked_{status}" if status else "blocked"
        if stop.is_set():
            return "stopped"
        return base

    def _publish(self, progress: Callable[[dict], None] | None, *, phase: str,
                 message: str | None = None, **fields) -> None:
        if progress is None:
            return
        transport = self._transport
        if transport is None:
            return
        evidence = transport.as_dict()
        payload = {"phase": phase, "message": message,
                   "http_requests": evidence["requests"]["used"],
                   "max_requests": evidence["requests"]["limit"],
                   "requests_per_sec_actual": evidence["requests_per_sec_actual"],
                   "failures": evidence["failures"], "retries": evidence["retries"],
                   "samples": len(transport.samples), "reference_reserve": transport.budget.reserve,
                   "run_id": transport.run_id}
        payload.update(fields)
        try:
            progress(payload)
        except Exception:  # noqa: BLE001
            log.debug("Fortuna validation: progress callback zlyhal", exc_info=True)

    # ------------------------------------------------------------------ prematch
    def _new_http(self, transport: RunTransport, lane: str) -> _TransportHTTP:
        inner = api.FortunaHTTP(base=BASE, min_interval=transport.limiter.interval, lane=lane,
                                session=self._session, clock=self._clock,
                                rate_wait=transport.limiter.wait, adaptive=False, max_in_flight=1)
        wrapped = _TransportHTTP(transport, inner)
        transport.http = wrapped
        self._last_http = wrapped
        return wrapped

    def _run_prematch_direct(self, transport: RunTransport, limits: dict, stop: threading.Event,
                             progress: Callable[[dict], None] | None, targets: list[str]) -> str:
        http = self._new_http(transport, lane="prematch")
        reason = "completed"
        for fid in targets[: limits["max_matches"]]:
            if stop.is_set():
                reason = "stopped"
                break
            if transport.budget.blocked is not None:
                reason = "blocked"
                break
            if transport.budget.remaining() <= 0:
                reason = "budget"
                break
            if len(transport.samples) >= limits["max_matches"]:
                break
            self._fetch_direct(transport, http, fid)
            self._publish(progress, phase="fetch", message=f"cielené načítanie {fid}",
                          samples=len(transport.samples))
        return reason

    def _fetch_direct(self, transport: RunTransport, http: _TransportHTTP, fid: str) -> None:
        path = DETAIL_PATH.format(fid=fid)
        res = http.get(path, None, endpoint="detail")
        if res.ok and isinstance(res.data, list):
            markets, parser_issues = parse_markets(res.data, REST, "detail",
                                                   res.finished_at or self._clock(), fixture_id=fid)
            self._update_record(fid, markets=tuple(markets), raw=res.data, raw_source="detail",
                                detail_at=res.finished_at, overview_at=None, ws_at=None, source="REST",
                                complete_detail=True,
                                stale=(self._clock() - (res.finished_at or self._clock())) > PREMATCH_STALE_SEC,
                                online=True, run_id=transport.run_id, parser_issues=parser_issues,
                                kind_hint=self._kind_from_markets(markets),
                                notes=["online REST detail (cielené podľa fixture id)"])
        elif res.error in ("budget", "sample_limit", "paused", "blocked"):
            return
        else:
            transport.target_errors.append({"fixture_id": fid, "error": res.error, "status": res.status})

    def _run_prematch(self, transport: RunTransport, limits: dict, stop: threading.Event,
                      progress: Callable[[dict], None] | None, sports: Sequence[str],
                      tournaments: Sequence[str], *, overview_batching: bool = False) -> str:
        http = self._new_http(transport, lane="prematch")
        config = PrematchConfig(mode="balanced", markets="overview" if overview_batching else "detail",
                                workers=1, overview_batch=limits["max_matches"] if overview_batching else 1,
                                overview_refresh=False, adaptive=False,
                                sports=tuple(str(s) for s in (sports or ())),
                                tournaments=tuple(str(t) for t in (tournaments or ())))
        engine = PrematchEngine(http, config, clock=self._clock)
        reason = "completed"
        now = self._clock()
        deadline = min(now + PREMATCH_DEADLINE_SEC,
                       now + (limits["max_requests"] / limits["requests_per_sec"]) + 30.0)
        discovery_deadline = min(deadline, now + PREMATCH_DISCOVERY_SEC)
        last_publish = 0.0
        try:
            last = -1
            stalls = 0
            while True:
                if stop.is_set():
                    reason = "stopped"
                    break
                if transport.budget.blocked is not None:
                    reason = "blocked"
                    break
                if transport.budget.remaining() <= 0:
                    reason = "budget"
                    break
                if len(transport.samples) >= limits["max_matches"]:
                    break
                if self._clock() >= discovery_deadline:
                    reason = "deadline" if self._clock() >= deadline else "stalled"
                    break
                engine.run_cycle(deadline=min(discovery_deadline, self._clock() + CYCLE_STEP_SEC),
                                 until_idle=True)
                views = engine.views()
                if len(transport.samples) >= limits["max_matches"]:
                    break
                if len(views) == last:
                    stalls += 1
                else:
                    last = len(views)
                    stalls = 0
                if stalls >= STALL_CYCLES:
                    reason = "stalled"
                    break
                if self._clock() - last_publish >= PROGRESS_SEC:
                    last_publish = self._clock()
                    self._publish(progress, phase="discover", message=f"objavených {len(views)} zápasov",
                                  fixtures_discovered=len(views))
            transport.discovered = len(engine.views())
            picks = [v.fixture.id for v in engine.views() if v.markets_at is None][: limits["max_matches"]]
            for fid in picks:
                if stop.is_set() or transport.budget.blocked is not None or transport.budget.remaining() <= 0:
                    break
                if len(transport.samples) >= limits["max_matches"]:
                    break
                engine.refresh_fixture(fid)
            self._publish(progress, phase="sample", message=f"vzorky: {len(transport.samples)}",
                          fixtures_discovered=transport.discovered)
            self._capture_prematch(engine, transport)
        finally:
            engine.close()
        return reason

    def _capture_prematch(self, engine: PrematchEngine, transport: RunTransport) -> None:
        for view in engine.views():
            if view.markets_at is None:
                continue
            fid = view.fixture.id
            detail_body = transport.detail_bodies.get(fid)
            overview_body = transport.overview_bodies.get(fid)
            if isinstance(detail_body, list):
                raw, raw_source = detail_body, "detail"
            elif isinstance(overview_body, list):
                raw, raw_source = overview_body, "overview"
            else:
                raw, raw_source = [asdict(m) for m in view.markets], "model"
            anchor = view.markets_at
            stale = anchor is None or (self._clock() - anchor) > PREMATCH_STALE_SEC
            self._update_record(fid, fixture=view.fixture, league_hint=view.league, markets=tuple(view.markets),
                                raw=raw, raw_source=raw_source, detail_at=view.detail_at,
                                overview_at=view.overview_at, ws_at=None, source="REST",
                                complete_detail=view.detail_at is not None, stale=stale, online=True,
                                run_id=transport.run_id,
                                notes=["online PREMATCH vzorka (REST)"],
                                stale_reason=(None if not stale else "snímka mimo okna čerstvosti"))

    # ------------------------------------------------------------------ live
    def _new_live(self, http: _TransportHTTP, transport: RunTransport, max_fixtures: int) -> Any:
        connect = self._ws_factory or _default_ws_factory

        def open_socket(url: str) -> Any:
            try:
                return connect(url)
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                if status in (401, 403, 429):
                    transport.block_websocket(status)
                raise

        kwargs = dict(http=http, sync=None, max_fixtures=max_fixtures, ws_factory=open_socket,
                      clock=self._clock, sleep=self._sleep, snapshot_workers=1)
        live = (self._live_factory(**kwargs) if self._live_factory is not None
                else FortunaLive(discovery_sec=120.0, heartbeat_sec=5.0, **kwargs))
        live.info_fetch = transport.info_fetch
        return live

    def _run_live(self, transport: RunTransport, limits: dict, stop: threading.Event,
                  progress: Callable[[dict], None] | None) -> str:
        http = self._new_http(transport, lane="live")
        live = self._new_live(http, transport, limits["max_matches"])
        reason = "completed"
        deadline = self._clock() + float(limits["live_seconds"] or DEFAULT_LIVE_SECONDS)
        last_publish = 0.0
        ws: dict = {}
        live.start()
        with self._lock:
            self._live_runtime = live
        keep_alive = False
        try:
            while True:
                if stop.is_set():
                    reason = "stopped"
                    break
                if transport.budget.blocked is not None:
                    reason = "blocked"
                    break
                if self._clock() >= deadline:
                    keep_alive = True
                    break
                if not transport.samples and transport.budget.remaining() <= 0:
                    reason = "budget"
                    break
                timeout = min(1.0, max(0.05, deadline - self._clock()))
                try:
                    live.wait_ready(timeout)
                except TypeError:
                    live.wait_ready(timeout=timeout)
                ws = self._capture_live(live, transport, stopped=False)
                if self._clock() - last_publish >= PROGRESS_SEC:
                    last_publish = self._clock()
                    self._publish(progress, phase="live", message="LIVE vzorka",
                                  ws_state=ws.get("state"), ws_at=ws.get("last_frame_at"),
                                  ws_frames=ws.get("frames"), fixtures_tracked=ws.get("fixtures"),
                                  samples=len(transport.samples))
                self._sleep(min(LIVE_POLL_SEC, max(0.0, deadline - self._clock())))
        finally:
            alive = (keep_alive and not stop.is_set() and transport.budget.blocked is None
                     and self._live_runtime_state(live) == "CONNECTED")
            if alive:
                ws = self._capture_live(live, transport, stopped=False)
                transport.discovered = int(ws.get("fixtures") or 0)
                self._publish(progress, phase="live_window_end",
                              message="LIVE runtime beží – čaká sa na finish_online()",
                              ws_state=ws.get("state"), ws_at=ws.get("last_frame_at"),
                              ws_frames=ws.get("frames"), samples=len(transport.samples))
            else:
                ws = self._stop_live_runtime(live)
                transport.discovered = int(ws.get("fixtures") or 0)
                self._publish(progress, phase="live_stop", message="LIVE runtime zastavený",
                              ws_state=ws.get("state"), ws_at=ws.get("last_frame_at"),
                              ws_frames=ws.get("frames"), samples=len(transport.samples))
        return reason

    def _live_runtime_state(self, live: Any) -> str | None:
        sync = getattr(live, "sync", None)
        if sync is None:
            return None
        try:
            return (sync.status() or {}).get("state")
        except Exception:  # noqa: BLE001
            return None

    def _stop_live_runtime(self, live: Any) -> dict:
        """Zastaví runtime, session označí ako ukončenú a spraví posledný (stale) capture."""
        try:
            live.stop()
        except Exception:  # noqa: BLE001
            log.debug("Fortuna validation: live.stop zlyhal", exc_info=True)
        sync = getattr(live, "sync", None)
        if sync is not None and self._live_runtime_state(live) != "DISCONNECTED":
            try:
                sync.on_session_end(self._clock(), "run_stopped")
            except Exception:  # noqa: BLE001
                pass
        transport = self._transport
        ws = self._capture_live(live, transport, stopped=True) if transport is not None else {}
        with self._lock:
            if self._live_runtime is live:
                self._live_runtime = None
        return ws

    def _capture_live(self, live: Any, transport: RunTransport, *, stopped: bool) -> dict:
        sync = getattr(live, "sync", None)
        try:
            status = live.status() or {}
        except Exception:  # noqa: BLE001
            status = {}
        sync_status = status.get("sync") if isinstance(status, dict) else None
        if not isinstance(sync_status, dict):
            try:
                sync_status = sync.status() if sync is not None else {}
            except Exception:  # noqa: BLE001
                sync_status = {}
        state = (sync_status or {}).get("state")
        messages = (sync_status or {}).get("messages") or {}
        frames = (sum(int(v) for v in messages.values() if isinstance(v, (int, float)))
                  if isinstance(messages, dict) else 0)
        try:
            raw_all = sync.raw() if sync is not None else {}
        except Exception:  # noqa: BLE001
            raw_all = {}
        session = raw_all.get("session") or {}
        last_frame_at = session.get("last_frame_at")
        stale_after = float(getattr(sync, "stale_after", WS_STALE_FALLBACK) or WS_STALE_FALLBACK)
        now = self._clock()
        connected = state == "CONNECTED"
        fixtures = raw_all.get("fixtures") or {}
        metrics = {"state": state, "stale": state != "CONNECTED", "frames": frames,
                   "fixtures": len(fixtures), "last_frame_at": last_frame_at,
                   "sessions": session.get("sessions"),
                   "messages": dict(messages) if isinstance(messages, dict) else {},
                   "tracked": len(fixtures) if connected else 0,
                   "messages_per_minute": (frames * 60 / (now - transport.opened_at)
                                           if now > transport.opened_at else None),
                   "reconnects": max(0, int(session.get("sessions") or 0) - 1)}
        transport.ws_metrics = metrics
        self._ws_metrics = metrics
        for fid, fx in sorted(fixtures.items()):
            if not isinstance(fx, dict):
                continue
            raw_markets = list((fx.get("markets") or {}).values())
            models = tuple(Market(**{**m, "outcomes": tuple(
                Outcome(**{k: v for k, v in o.items() if k != "available"})
                for o in m.get("outcomes", ()))}) for m in raw_markets)
            ws_times = [float(t) for t in (fx.get("last_ws") or {}).values() if t]
            ws_at = max(ws_times) if ws_times else None
            synced = bool(fx.get("synced"))
            detail_at = fx.get("synced_at") if synced else None
            anchor = ws_at or detail_at or (fx.get("received_at") or None)
            unusable = list(fx.get("unusable") or [])
            stale = (stopped or not connected or bool(fx.get("deleted")) or bool(unusable)
                     or anchor is None or (now - anchor) > stale_after)
            fixture_data = fx["fixture"]
            fixture = Fixture(**{**fixture_data, "participants": tuple(
                Participant(**p) for p in fixture_data.get("participants", ()))})
            self._update_record(
                fid, fixture=fixture, league_hint=fx.get("league"),
                markets=models, retain=True, ambiguous=fx.get("ambiguous", ()),
                raw=raw_markets, raw_source="engine_projection", detail_at=detail_at,
                overview_at=None, ws_at=ws_at, source="WS" if ws_times else "REST",
                complete_detail=synced, stale=stale, online=True, run_id=transport.run_id,
                kind_hint=fx.get("kind") or LIVE, notes=["LIVE raw = LiveSync projekcia (snímka+WS, aj nepoužiteľné trhy)"],
                stale_reason=(None if (connected and not stale)
                              else ("LIVE spojenie nie je aktívne" if not connected
                                    else "ceny mimo okna čerstvosti")))
        return metrics


    # ------------------------------------------------------------------ zápis záznamu
    def _update_record(self, fid: str, *, fixture: Fixture | None = None, league_hint: str | None = None,
                       markets: Sequence | None = None, retain: bool = False, raw: Any = None,
                       raw_source: str | None = None, detail_at: float | None = None,
                       overview_at: float | None = None, ws_at: float | None = None,
                       source: str | None = None, complete_detail: bool | None = None,
                       stale: bool | None = None, online: bool = True, run_id: str | None = None,
                       parser_issues: Issues | None = None, notes: Sequence[str] = (),
                       kind_hint: str | None = None, stale_reason: str | None = None,
                       ambiguous: Sequence[str] = ()) -> dict:
        with self._lock:
            prev = self._records.get(fid)
            if fixture is None:
                fixture = prev["fixture"] if prev is not None else None
            elif self._fixture_is_unknown(fixture) and prev is not None and not self._fixture_is_unknown(prev["fixture"]):
                fixture = prev["fixture"]
            if fixture is None:
                fixture = self._unknown_fixture(fid, kind_hint or "PREMATCH", detail_at or 0.0)
            if markets is not None:
                models = list(markets)
                markets_json = [asdict(m) for m in models]
                norm, diag = self._normalization(fixture, models)
            elif retain and prev is not None:
                markets_json = prev["markets_json"]
                norm = prev["normalization"]
                diag = prev["normalization_diagnostics"]
            else:
                markets_json, norm, diag = [], {}, {}
            for mid in ambiguous:
                if mid in norm:
                    norm[mid] = {"normalized": False, "keys": [],
                                 "reason": "nejednoznačné poradie REST/WS; engine trh nepoužíva"}
            outcome_count = sum(len(m.get("outcomes") or ()) for m in markets_json)
            channels = dict(prev["channels"]) if prev is not None else {}
            if markets is not None and raw_source:
                if raw_source == "overview":
                    channels.update({"overview": True, "overview_markets": len(markets_json),
                                     "overview_outcomes": outcome_count})
                elif raw_source in ("detail", "engine_projection"):
                    channels.update({"detail": True, "detail_markets": len(markets_json),
                                     "detail_outcomes": outcome_count})
            notes_all = list(prev["notes"]) if prev is not None else []
            for note in notes:
                if note not in notes_all:
                    notes_all.append(note)

            def keep(new, key):
                if not retain or prev is None:
                    return new
                old = prev.get(key)
                if new is None:
                    return old
                if old is None:
                    return new
                if isinstance(new, (int, float)) and isinstance(old, (int, float)):
                    return max(new, old)
                return new

            record = {
                "fixture": fixture,
                "sport_name": self._sport_name_for(fixture) or (prev or {}).get("sport_name"),
                "league": (league_hint if league_hint is not None else self._league_for(fixture))
                          or (prev or {}).get("league"),
                "category_name": (self._categories.get(fixture.category_id or "", {}).get("name")
                                  or (prev or {}).get("category_name")),
                "markets_json": markets_json, "market_count": len(markets_json),
                "outcome_count": outcome_count,
                "raw": raw if raw is not None else ((prev or {}).get("raw") if retain else None),
                "raw_source": raw_source or (prev or {}).get("raw_source"),
                "detail_at": keep(detail_at, "detail_at"),
                "overview_at": keep(overview_at, "overview_at"),
                "ws_at": keep(ws_at, "ws_at"),
                "source": source or (prev or {}).get("source") or REST,
                "complete_detail": keep(complete_detail if complete_detail is not None
                                        else (prev or {}).get("complete_detail", False), "complete_detail"),
                "stale": stale if stale is not None else (prev or {}).get("stale", True),
                "stale_reason": stale_reason or (prev or {}).get("stale_reason"),
                "online": online, "run_id": run_id, "captured_at": self._clock() if online else None,
                "channels": channels, "notes": notes_all,
                "parser_issues": (parser_issues.as_dict() if parser_issues is not None
                                  else (prev or {}).get("parser_issues", {})),
                "normalization": norm, "normalization_diagnostics": diag,
            }
            self._records[fid] = record
            self._rebuild(fid)
            return record
