"""Jednosmerný konzument prekrytia stávkoviek (`surebet-overlap/1`) a kapacitne vedomé plánovanie.

Kolektory nikdy nevolajú Matching; len pasívne čítajú ohraničený verzionovaný snapshot z Inspectora/Scannera.
Ciele obnovy (refresh targets a background deadlines) sú **kapacitne závislé ciele**, nie bezpodmienečné
záruky: pri preťažení plánovač nezvyšuje tempo nad rozpočet, ale hlási zmeškané ciele, deteguje nedostatok
kapacity a drží rezervu pre nespárované zápasy, aby nedošlo k trvalému hladovaniu.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

SCHEMA = "surebet-overlap/1"
MAX_ENTRIES_TOTAL = 50_000
DEFAULT_TTL_SEC = 180.0
MIN_MULTIPLIER = 0.25

PROVENANCE_VERIFIED = frozenset(("verified_anchor", "verified_registry"))
PROVENANCE_ALL = PROVENANCE_VERIFIED | frozenset(("diagnostic_high", "diagnostic_candidate"))


@dataclass(frozen=True, slots=True)
class OverlapEntry:
    bookmaker_count: int
    identity_confidence: float
    identity_provenance: str
    compatible_market_families: int = 0
    active_arb_candidate: bool = False
    best_profit_pct: float | None = None
    start_ts: float | None = None

    @property
    def refresh_priority(self) -> bool:
        """Iba poradie zberu. Diagnostický prekryv nikdy nepotvrdzuje identitu."""
        return self.active_arb_candidate or self.bookmaker_count >= 2

    def priority_multiplier(self) -> float:
        """Násobiteľ cieľového intervalu obnovy (menší = vyššia priorita). Bez záznamu platí 1.0.

        Akceleruje len overená identita (`verified_anchor`/`verified_registry`) alebo aktívny
        arbitrážny kandidát. Diagnostické hinty (`diagnostic_*`) sú fuzzy zhody bez dôkazu identity
        – plánovač ich nikdy nezrýchľuje, pretože zrýchlenie obnovy na základe neoverenej zhody
        by znamenalo dôverovať fuzzy/same-ID párovaniu rozpočtom zberu.
        """
        mult = 1.0
        if self.active_arb_candidate:
            mult = min(mult, 0.35)
        elif self.identity_provenance in PROVENANCE_VERIFIED:
            if self.bookmaker_count >= 3:
                mult = min(mult, 0.55)
            elif self.bookmaker_count >= 2:
                mult = min(mult, 0.70)
        else:
            return 1.0
        if self.compatible_market_families >= 5:
            mult *= 0.85
        return max(MIN_MULTIPLIER, round(mult, 4))


@dataclass(frozen=True)
class OverlapSnapshot:
    version: int
    generated_at: float
    ttl_sec: float
    producer: str
    books: Mapping[str, Mapping[str, OverlapEntry]] = field(default_factory=dict)
    epoch: str | None = None

    def is_fresh(self, now: float) -> bool:
        return math.isfinite(self.generated_at) and math.isfinite(self.ttl_sec) and now <= self.generated_at + self.ttl_sec


def _is_finite_num(v: Any) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def parse_overlap_snapshot(raw: Mapping[str, Any]) -> OverlapSnapshot:
    if not isinstance(raw, Mapping) or raw.get("schema") != SCHEMA:
        raise ValueError(f"Neplatná schéma overlap signálu: očakávam {SCHEMA!r}")
    version = raw.get("version")
    generated_at = raw.get("generated_at")
    ttl_sec = raw.get("ttl_sec", DEFAULT_TTL_SEC)
    producer = str(raw.get("producer") or "unknown")
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise ValueError("version musí byť nezáporné celé číslo")
    if not _is_finite_num(generated_at):
        raise ValueError("generated_at musí byť konečný unix čas")
    if not _is_finite_num(ttl_sec) or ttl_sec <= 0:
        raise ValueError("ttl_sec musí byť kladné číslo")
    books_raw = raw.get("books")
    if not isinstance(books_raw, Mapping):
        raise ValueError("books musí byť objekt")
    books: dict[str, dict[str, OverlapEntry]] = {}
    total = 0
    for bk, entries in books_raw.items():
        if not isinstance(bk, str) or not bk or not isinstance(entries, Mapping):
            continue
        parsed_book: dict[str, OverlapEntry] = {}
        for fid, item in entries.items():
            if total >= MAX_ENTRIES_TOTAL:
                break
            if not isinstance(fid, str) or not fid or not isinstance(item, Mapping):
                continue
            bc = item.get("bookmaker_count", 0)
            conf = item.get("identity_confidence", 0.0)
            prov = str(item.get("identity_provenance") or "diagnostic_candidate")
            if isinstance(bc, bool) or not isinstance(bc, int) or bc < 2:
                continue
            if not _is_finite_num(conf):
                continue
            if prov not in PROVENANCE_ALL:
                prov = "diagnostic_candidate"
            fams = item.get("compatible_market_families", 0)
            fams = fams if isinstance(fams, int) and not isinstance(fams, bool) and fams >= 0 else 0
            best = item.get("best_profit_pct")
            best = float(best) if _is_finite_num(best) else None
            start = item.get("start_ts")
            start = float(start) if _is_finite_num(start) else None
            parsed_book[fid] = OverlapEntry(
                bookmaker_count=bc,
                identity_confidence=max(0.0, min(1.0, float(conf))),
                identity_provenance=prov,
                compatible_market_families=fams,
                active_arb_candidate=bool(item.get("active_arb_candidate", False)),
                best_profit_pct=best,
                start_ts=start,
            )
            total += 1
        if parsed_book:
            books[bk] = parsed_book
    epoch = raw.get("epoch")
    epoch = str(epoch)[:64] if isinstance(epoch, str) and epoch else None
    return OverlapSnapshot(version=version, generated_at=float(generated_at), ttl_sec=float(ttl_sec),
                           producer=producer, books=books, epoch=epoch)


class OverlapConsumer:
    """Pasívny konzument `surebet-overlap/1` (lokálny súbor alebo loopback HTTP URL) s bezchybnou degradáciou."""

    def __init__(self, path: str | Path | None = None, *, url: str | None = None,
                 poll_interval_sec: float = 10.0, timeout_sec: float = 1.5,
                 clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else None
        self.url = str(url).strip() if url else None
        self._poll_interval_sec = max(0.5, float(poll_interval_sec))
        self._timeout_sec = max(0.2, float(timeout_sec))
        self._clock = clock
        self._snapshot: OverlapSnapshot | None = None
        self._mtime: float | None = None
        self._last_http_poll: float = 0.0
        self._error: str | None = None

    def apply(self, raw: Mapping[str, Any]) -> bool:
        """Aplikuje novší snapshot; odstránené ID stratia prioritu ihneď.

        Verzie sa porovnávajú len v rámci toho istého `epoch`. Reštart producenta začína
        verziu znovu od nízkych čísel, takže porovnanie len podľa `version` by konzumenta
        natrvalo zamrzlo na poslednom snapshote pred reštartom – nový epoch sa preto prijme vždy.
        """
        try:
            snap = parse_overlap_snapshot(raw)
        except (ValueError, TypeError) as e:
            self._error = str(e)
            return False
        cur = self._snapshot
        if cur is not None and snap.epoch == cur.epoch and snap.version < cur.version:
            return False
        self._snapshot = snap
        self._error = None
        return True

    def _reload_http(self) -> bool:
        if not self.url:
            return False
        now = self._clock()
        if self._last_http_poll and (now - self._last_http_poll) < self._poll_interval_sec:
            return False
        self._last_http_poll = now
        try:
            import urllib.request
            with urllib.request.urlopen(self.url, timeout=self._timeout_sec) as resp:
                raw = resp.read(8 * 1024 * 1024)
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:
            self._error = f"http:{type(e).__name__}"
            return False
        return self.apply(data)

    def reload(self) -> bool:
        if self.path is not None:
            try:
                st = self.path.stat()
            except FileNotFoundError:
                self._error = "missing"
                return self._reload_http() if self.url else False
            except OSError as e:
                self._error = str(e)
                return self._reload_http() if self.url else False
            if self._mtime is not None and st.st_mtime == self._mtime:
                return False
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError) as e:
                self._error = str(e)
                return False
            self._mtime = st.st_mtime
            return self.apply(data)
        if self.url:
            return self._reload_http()
        return False

    def active_snapshot(self, now: float | None = None) -> OverlapSnapshot | None:
        t = self._clock() if now is None else now
        if self._snapshot is None or not self._snapshot.is_fresh(t):
            return None
        return self._snapshot

    def entry(self, bookmaker: str, fixture_id: str, now: float | None = None) -> OverlapEntry | None:
        snap = self.active_snapshot(now)
        if snap is None:
            return None
        book_map = snap.books.get(bookmaker)
        return book_map.get(fixture_id) if book_map else None

    def book_entries(self, bookmaker: str, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Serializovateľný výrez pre jednu stávkovku (používa Gateway v `/api/ingest-wanted`)."""
        snap = self.active_snapshot(now)
        if snap is None:
            return {}
        book_map = snap.books.get(bookmaker)
        if not book_map:
            return {}
        return {
            fid: {
                "bookmaker_count": e.bookmaker_count,
                "identity_confidence": e.identity_confidence,
                "identity_provenance": e.identity_provenance,
                "compatible_market_families": e.compatible_market_families,
                "active_arb_candidate": e.active_arb_candidate,
                "best_profit_pct": e.best_profit_pct,
                "start_ts": e.start_ts,
                "multiplier": e.priority_multiplier(),
            }
            for fid, e in book_map.items()
        }

    def multiplier(self, bookmaker: str, fixture_id: str, now: float | None = None) -> float:
        e = self.entry(bookmaker, fixture_id, now)
        return e.priority_multiplier() if e is not None else 1.0

    def effective_target_sec(self, base_target_sec: float, bookmaker: str, fixture_id: str,
                             now: float | None = None, *, floor_sec: float = 15.0) -> float:
        e = self.entry(bookmaker, fixture_id, now)
        if e is None:
            return base_target_sec
        return max(floor_sec, round(base_target_sec * e.priority_multiplier(), 2))

    def status(self, now: float | None = None) -> dict[str, Any]:
        t = self._clock() if now is None else now
        snap = self._snapshot
        fresh = snap is not None and snap.is_fresh(t)
        return {
            "available": fresh,
            "stale": snap is not None and not fresh,
            "version": snap.version if snap is not None else None,
            "epoch": snap.epoch if snap is not None else None,
            "age_sec": round(t - snap.generated_at, 1) if snap is not None else None,
            "ttl_sec": snap.ttl_sec if snap is not None else None,
            "producer": snap.producer if snap is not None else None,
            "books": len(snap.books) if snap is not None else 0,
            "entries": sum(len(v) for v in snap.books.values()) if snap is not None else 0,
            "error": self._error,
        }


def default_overlap_consumer(*, path: str | Path | None = None, url: str | None = None,
                             env: Mapping[str, str] | None = None) -> OverlapConsumer | None:
    """Vytvorí `OverlapConsumer` z explicitných parametrov alebo z `SUREBET_OVERLAP_FILE` / `SUREBET_OVERLAP_URL`."""
    import os
    e = os.environ if env is None else env
    p = path or (e.get("SUREBET_OVERLAP_FILE") or "").strip() or None
    u = url or (e.get("SUREBET_OVERLAP_URL") or "").strip() or None
    if p is None and u is None:
        return None
    cons = OverlapConsumer(p, url=u)
    cons.reload()
    return cons

@dataclass(frozen=True, slots=True)
class ScheduledTask:
    fixture_id: str
    age_sec: float
    target_sec: float
    matched: bool
    initial_missing: bool = False
    active_arb: bool = False
    remaining_ttl_sec: float | None = None
    start_in_sec: float | None = None

    @property
    def urgency(self) -> float:
        if self.target_sec <= 0:
            return float("inf")
        score = self.age_sec / self.target_sec
        # Hroziaci štart je strata príležitosti: kurzy prematch zápasu po výkope už nepomôžu.
        if self.start_in_sec is not None and math.isfinite(self.start_in_sec) and self.start_in_sec >= 0:
            if self.start_in_sec <= 1800.0:
                score *= 1.6
            elif self.start_in_sec <= 7200.0:
                score *= 1.25
        if self.active_arb:
            score += 2.0
        if self.initial_missing:
            score += 1.5
        if self.remaining_ttl_sec is not None and self.remaining_ttl_sec <= 30.0:
            score += 0.5
        return score


@dataclass(frozen=True)
class CapacityAssessment:
    available_rps: float
    required_rps: float
    overload_ratio: float
    capacity_insufficient: bool
    total_tasks: int
    missed_targets: int
    missed_matched_targets: int
    missed_background_targets: int
    max_background_age_sec: float
    selected_ids: tuple[str, ...]
    background_reserved_used: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "available_rps": round(self.available_rps, 3),
            "required_rps": round(self.required_rps, 3),
            "overload_ratio": round(self.overload_ratio, 3),
            "capacity_insufficient": self.capacity_insufficient,
            "total_tasks": self.total_tasks,
            "missed_targets": self.missed_targets,
            "missed_matched_targets": self.missed_matched_targets,
            "missed_background_targets": self.missed_background_targets,
            "max_background_age_sec": round(self.max_background_age_sec, 1),
            "background_reserved_used": self.background_reserved_used,
        }


def select_capacity_aware_batch(tasks: Iterable[ScheduledTask], *, batch_size: int, available_rps: float,
                                background_reserve_share: float = 0.15) -> CapacityAssessment:
    """Vyberie ďalšiu dávku úloh s kapacitnou diagnostikou a ochranou proti hladovaniu.

    Ciele (`target_sec`) sú kapacitne závislé ciele: ak `required_rps > available_rps`, plánovač
    neporuší rozpočet, ale oznámi `capacity_insufficient=True`, uprednostní najnaliehavejšie
    spárované/kandidátske úlohy a vyhradí `background_reserve_share` slotov pre nespárované pozadie.
    """
    items = list(tasks)
    if batch_size < 0:
        raise ValueError("batch_size musí byť nezáporné")
    if not 0.0 <= background_reserve_share <= 0.5:
        raise ValueError("background_reserve_share musí byť v rozsahu [0.0, 0.5]")
    required_rps = sum(1.0 / max(1.0, t.target_sec) for t in items)
    avail = max(0.0, float(available_rps))
    overload_ratio = required_rps / avail if avail > 0 else (float("inf") if required_rps > 0 else 0.0)
    missed_matched = sum(1 for t in items if t.matched and t.age_sec > t.target_sec)
    missed_bg = sum(1 for t in items if not t.matched and t.age_sec > t.target_sec)
    max_bg_age = max((t.age_sec for t in items if not t.matched), default=0.0)

    matched_q = sorted((t for t in items if t.matched), key=lambda t: (-t.urgency, -t.age_sec, t.fixture_id))
    bg_q = sorted((t for t in items if not t.matched), key=lambda t: (-t.urgency, -t.age_sec, t.fixture_id))

    reserve = min(len(bg_q), max(1, int(math.floor(batch_size * background_reserve_share)))) if (
        batch_size > 0 and background_reserve_share > 0 and bg_q) else 0
    selected: list[ScheduledTask] = []
    # Rezerva pozadia zabráni nekonečnému hladovaniu aj pri trvalom preťažení.
    bg_take = bg_q[:reserve]
    selected.extend(bg_take)
    rem_matched = matched_q
    rem_bg = bg_q[reserve:]
    # Zvyšok kapacity dostanú najnaliehavejšie úlohy (spárované pred pozadím, ak majú rovnakú naliehavosť).
    rest_pool = sorted(rem_matched + rem_bg, key=lambda t: (-t.urgency, 0 if t.matched else 1, -t.age_sec, t.fixture_id))
    selected.extend(rest_pool[:max(0, batch_size - len(selected))])

    return CapacityAssessment(
        available_rps=avail,
        required_rps=required_rps,
        overload_ratio=overload_ratio,
        capacity_insufficient=required_rps > avail,
        total_tasks=len(items),
        missed_targets=missed_matched + missed_bg,
        missed_matched_targets=missed_matched,
        missed_background_targets=missed_bg,
        max_background_age_sec=max_bg_age,
        selected_ids=tuple(t.fixture_id for t in selected),
        background_reserved_used=len(bg_take),
    )


def sample_overlap_snapshot(now: float = 1_764_883_200.0) -> dict[str, Any]:
    """Deterministická offline testovacia snímka `surebet-overlap/1` pre všetky downstream workstreamy."""
    return {
        "schema": SCHEMA,
        "version": 1,
        "generated_at": now,
        "ttl_sec": DEFAULT_TTL_SEC,
        "producer": "fixture",
        "books": {
            "FortunaSK": {
                "ufo:mtch:arb1": {
                    "bookmaker_count": 3,
                    "identity_confidence": 0.99,
                    "identity_provenance": "verified_anchor",
                    "compatible_market_families": 8,
                    "active_arb_candidate": True,
                    "best_profit_pct": 2.4,
                    "start_ts": now + 1800.0,
                },
                "ufo:mtch:pair2": {
                    "bookmaker_count": 2,
                    "identity_confidence": 0.95,
                    "identity_provenance": "verified_registry",
                    "compatible_market_families": 4,
                    "active_arb_candidate": False,
                    "best_profit_pct": None,
                    "start_ts": now + 7200.0,
                },
            },
            "NikeSK": {
                "ev_arb1": {
                    "bookmaker_count": 3,
                    "identity_confidence": 0.99,
                    "identity_provenance": "verified_anchor",
                    "compatible_market_families": 8,
                    "active_arb_candidate": True,
                    "best_profit_pct": 2.4,
                    "start_ts": now + 1800.0,
                },
            },
            "Tipos": {
                "tp_arb1": {
                    "bookmaker_count": 3,
                    "identity_confidence": 0.99,
                    "identity_provenance": "verified_anchor",
                    "compatible_market_families": 6,
                    "active_arb_candidate": True,
                    "best_profit_pct": 2.4,
                    "start_ts": now + 1800.0,
                },
            },
        },
    }
