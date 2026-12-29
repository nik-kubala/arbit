"""Autoritatívny producent signálu prekrytia stávkoviek (`surebet-overlap/1`, C3).

Produkuje jeden ohraničený verzionovaný snapshot pre `OverlapConsumer` v zberačoch a Gateway:
- Verifikované skupiny z `Resolution.confirmed` dostávajú `identity_provenance` =
  `"verified_anchor"` (ak dôkaz stojí na externom ID kotvy) alebo `"verified_registry"`.
- Diagnostickí kandidáti z `confidence.candidates` môžu tvoriť iba ohraničený plánovací hint
  (`"diagnostic_high"` / `"diagnostic_candidate"`), nikdy dôkaz identity ani publikácie.
- Počíta počet nezávislých rodín stávkoviek (`bookmaker_count`), počet kompatibilných
  kanonických rodín trhov (`compatible_market_families`), aktívne arbitrážne kandidáty
  (`active_arb_candidate`, `best_profit_pct`) a `start_ts`.
- Pri reštarte procesu nastaví nové `epoch`, pri každej zmene kohort alebo revokácii
  identity zvýši `version` a vystaví `revoked_ids` pre diagnostiku a okamžité odobratie priority.
- Podporuje atómový zápis do JSON súboru (`os.replace`) aj HTTP endpoint `GET /api/overlap/v1`.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..arbitrage import book_family
from ..ingestion.overlap import (
    DEFAULT_TTL_SEC,
    MAX_ENTRIES_TOTAL,
    PROVENANCE_VERIFIED,
    SCHEMA,
    parse_overlap_snapshot,
)
from ..markets import parse as parse_market
from ..models import Event, SnapshotMarkets, Surebet


def _parse_member(member_id: str) -> tuple[str, str] | None:
    if not isinstance(member_id, str) or ":" not in member_id:
        return None
    book, fid = member_id.split(":", 1)
    if not book or not fid:
        return None
    return book, fid


def _compatible_market_families(event: Event) -> int:
    """Počet kanonických rodín trhov, na ktorých sa prekrývajú aspoň 2 rôzne rodiny stávkoviek."""
    fams_books: dict[str, set[str]] = {}
    markets = event.markets
    if isinstance(markets, SnapshotMarkets):
        for src, swapped in markets._flat_parts():
            meta = src._meta
            compact_family = book_family(meta[0]) if meta is not None and meta[0] else None
            items = src._data.items()
            if swapped:
                # Rovnaké kľúče ako v zlúčenom pohľade, bez vytvárania Quote.
                items = ((key, src._data[original]) for key, original in src._swap_map().items())
            for mkey, rows in items:
                if not rows:
                    continue
                books = fams_books.setdefault(parse_market(mkey).family, set())
                # Kompaktná pätica má na pozícii 1 cenu. Staršia osmica nesie vlastnú knihu.
                if meta is not None and len(rows[0]) == 5:
                    if compact_family is not None:
                        books.add(compact_family)
                    continue
                for row in rows:
                    if row[1]:
                        books.add(book_family(row[1]))
        return sum(len(books) >= 2 for books in fams_books.values())
    for mkey, outcomes in (markets or {}).items():
        if not outcomes:
            continue
        bset = fams_books.setdefault(parse_market(mkey).family, set())
        for quotes in outcomes.values():
            for q in quotes:
                if q.bookmaker:
                    bset.add(book_family(q.bookmaker))
    return sum(1 for bset in fams_books.values() if len(bset) >= 2)


def _provenance_for_verified(event: Event) -> str:
    proof = event.identity_proof
    if proof is None:
        return "verified_registry"
    if getattr(proof, "anchor_bridge", False):
        return "verified_anchor"
    sigs = getattr(proof, "signatures", None) or {}
    if any(getattr(sig, "anchors", None) for sig in sigs.values()):
        return "verified_anchor"
    return "verified_registry"


def _event_start_ts(event: Event) -> float | None:
    if event.native_start is not None and math.isfinite(event.native_start):
        return float(event.native_start)
    if event.start is not None and event.start.utcoffset() is not None:
        ts = event.start.timestamp()
        if math.isfinite(ts):
            return float(ts)
    return None


class OverlapProducer:
    """Autoritatívny producent snapshotov `surebet-overlap/1` (thread-safe)."""

    def __init__(
        self,
        *,
        producer: str = "inspector",
        ttl_sec: float = DEFAULT_TTL_SEC,
        output_path: str | Path | None = None,
        max_entries: int = MAX_ENTRIES_TOTAL,
        max_diagnostic_entries: int = 10_000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._lock = threading.Lock()
        self._producer = producer
        self._ttl_sec = max(5.0, float(ttl_sec))
        self._output_path = Path(output_path) if output_path is not None else None
        self._max_entries = max(1, min(int(max_entries), MAX_ENTRIES_TOTAL))
        self._max_diagnostic_entries = max(0, min(int(max_diagnostic_entries), self._max_entries))
        self._clock = clock
        self._epoch = f"{int(clock())}-{uuid.uuid4().hex[:8]}"
        self._version = 0
        self._registry_revision: str | None = None
        self._prev_keys: set[tuple[str, str]] = set()
        self._latest: dict[str, Any] | None = None

    @property
    def epoch(self) -> str:
        return self._epoch

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def build_and_publish(
        self,
        *,
        verified_events: Sequence[Event] = (),
        diagnostic_candidates: Sequence[Any] = (),
        active_surebets: Sequence[Surebet] = (),
        registry_revision: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Zostaví ohraničený snapshot `surebet-overlap/1`, uloží ho a prípadne zapíše na disk.

        Overené kohorty majú vždy prednosť pred diagnostickými hintmi. Odstránené alebo
        revokované `(bookmaker, fixture_id)` sa objavia v `revoked_ids` a zmiznú z `books`.
        """
        t = self._clock() if now is None else float(now)

        # Mapa aktívnych arbitrážnych kandidátov podľa (bookmaker, fixture_id) -> best_profit_pct
        arb_profit: dict[tuple[str, str], float] = {}
        for sb in active_surebets:
            if not isinstance(sb.profit_pct, (int, float)) or not math.isfinite(sb.profit_pct):
                continue
            pct = float(sb.profit_pct)
            for leg in sb.legs:
                ref = leg.quote.ref if leg.quote is not None else None
                if leg.bookmaker and ref:
                    k = (leg.bookmaker, ref)
                    prev = arb_profit.get(k)
                    if prev is None or pct > prev:
                        arb_profit[k] = pct

        # 1. Overené kohorty (prioritné)
        verified_rows: list[tuple[str, str, dict[str, Any]]] = []
        seen: set[tuple[str, str]] = set()
        for ev in verified_events:
            if ev.identity_proof is None:
                continue
            members = [m for m in (ev.members or ()) if _parse_member(m) is not None]
            if len(members) < 2:
                continue
            parsed = [_parse_member(m) for m in members]
            parsed = [p for p in parsed if p is not None]
            families = {book_family(b) for b, _ in parsed}
            if len(families) < 2:
                continue
            prov = _provenance_for_verified(ev)
            comp_fams = _compatible_market_families(ev)
            start_ts = _event_start_ts(ev)
            for book, fid in parsed:
                key = (book, fid)
                if key in seen:
                    continue
                seen.add(key)
                best = arb_profit.get(key)
                entry = {
                    "bookmaker_count": len(families),
                    "identity_confidence": 1.0,
                    "identity_provenance": prov,
                    "compatible_market_families": comp_fams,
                    "active_arb_candidate": best is not None,
                    "best_profit_pct": round(best, 4) if best is not None else None,
                    "start_ts": start_ts,
                }
                verified_rows.append((book, fid, entry))

        # 2. Diagnostické hinty (ohraničené, nikdy nie verified)
        diag_rows: list[tuple[str, str, dict[str, Any]]] = []
        for cand in diagnostic_candidates:
            if len(diag_rows) >= self._max_diagnostic_entries:
                break
            evs = getattr(cand, "events", None) or ()
            if len(evs) < 2:
                continue
            parsed = []
            for e in evs:
                p = _parse_member(getattr(e, "id", ""))
                if p is not None:
                    parsed.append((p[0], p[1], e))
            families = {book_family(b) for b, _, _ in parsed}
            if len(families) < 2:
                continue
            conf = float(getattr(cand, "score", 0.0) or 0.0)
            if conf > 1.0:
                conf = min(1.0, conf / 100.0)
            conf = max(0.0, min(0.99, conf))
            prov = "diagnostic_high" if conf >= 0.85 else "diagnostic_candidate"
            start_ts = _event_start_ts(parsed[0][2]) if parsed else None
            for book, fid, _ in parsed:
                key = (book, fid)
                if key in seen:
                    continue
                seen.add(key)
                entry = {
                    "bookmaker_count": len(families),
                    "identity_confidence": round(conf, 4),
                    "identity_provenance": prov,
                    "compatible_market_families": 0,
                    "active_arb_candidate": False,
                    "best_profit_pct": None,
                    "start_ts": start_ts,
                }
                diag_rows.append((book, fid, entry))

        # Deterministické zoradenie a ohraničenie MAX_ENTRIES_TOTAL (verified vždy pred diagnostic)
        verified_rows.sort(key=lambda r: (
            not r[2]["active_arb_candidate"],
            -r[2]["bookmaker_count"],
            -r[2]["compatible_market_families"],
            r[0],
            r[1],
        ))
        diag_rows.sort(key=lambda r: (
            -r[2]["identity_confidence"],
            -r[2]["bookmaker_count"],
            r[0],
            r[1],
        ))
        selected = (verified_rows + diag_rows)[: self._max_entries]
        books: dict[str, dict[str, dict[str, Any]]] = {}
        cur_keys: set[tuple[str, str]] = set()
        verified_count = 0
        diagnostic_count = 0
        for book, fid, entry in selected:
            books.setdefault(book, {})[fid] = entry
            cur_keys.add((book, fid))
            if entry["identity_provenance"] in PROVENANCE_VERIFIED:
                verified_count += 1
            else:
                diagnostic_count += 1

        with self._lock:
            self._version += 1
            revoked = sorted(f"{b}:{f}" for (b, f) in (self._prev_keys - cur_keys))
            rev_changed = (
                registry_revision is not None
                and self._registry_revision is not None
                and registry_revision != self._registry_revision
            )
            self._registry_revision = registry_revision
            self._prev_keys = cur_keys
            payload: dict[str, Any] = {
                "schema": SCHEMA,
                "version": self._version,
                "epoch": self._epoch,
                "generated_at": round(t, 3),
                "ttl_sec": self._ttl_sec,
                "producer": self._producer,
                "registry_revision": registry_revision,
                "registry_changed": rev_changed,
                "stats": {
                    "verified_entries": verified_count,
                    "diagnostic_entries": diagnostic_count,
                    "total_entries": verified_count + diagnostic_count,
                    "revoked_count": len(revoked),
                    "truncated": (len(verified_rows) + len(diag_rows)) > self._max_entries,
                },
                "revoked_ids": revoked[:2000],
                "books": books,
            }
            # Sebakontrola proti oficiálnemu Wave 0 parseru kontraktu C3
            parse_overlap_snapshot(payload)
            self._latest = payload

        if self._output_path is not None:
            self._atomic_write(payload)
        return payload

    def revoke_all(self, *, reason: str = "registry_revoked", now: float | None = None) -> dict[str, Any]:
        """Okamžite zneplatní všetky doterajšie záznamy novou verziou prázdneho snapshotu."""
        payload = self.build_and_publish(verified_events=(), diagnostic_candidates=(),
                                         active_surebets=(), now=now)
        payload["revoke_reason"] = reason
        if self._output_path is not None:
            self._atomic_write(payload)
        return payload

    def latest(self, *, now: float | None = None) -> dict[str, Any]:
        """Posledný publikovaný snapshot (alebo prázdny platný `surebet-overlap/1`)."""
        with self._lock:
            if self._latest is not None:
                return dict(self._latest)
            t = self._clock() if now is None else float(now)
            return {
                "schema": SCHEMA,
                "version": self._version,
                "epoch": self._epoch,
                "generated_at": round(t, 3),
                "ttl_sec": self._ttl_sec,
                "producer": self._producer,
                "registry_revision": self._registry_revision,
                "registry_changed": False,
                "stats": {"verified_entries": 0, "diagnostic_entries": 0,
                          "total_entries": 0, "revoked_count": 0, "truncated": False},
                "revoked_ids": [],
                "books": {},
            }

    def _atomic_write(self, payload: Mapping[str, Any]) -> None:
        assert self._output_path is not None
        self._output_path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".overlap-", suffix=".tmp", dir=str(self._output_path.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._output_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def register_overlap_route(routes, producer: OverlapProducer, *, path: str = "/api/overlap/v1") -> None:
    """Zaregistruje `GET /api/overlap/v1` na `RouteRegistry` (alebo `server.routes`)."""
    reg = getattr(routes, "routes", routes)

    def _handle(query: dict[str, str], _headers=None):
        snap = producer.latest()
        book = query.get("book") or None
        if book:
            filtered = dict(snap)
            bmap = snap.get("books") or {}
            filtered["books"] = {book: bmap[book]} if book in bmap else {}
            return 200, filtered
        return 200, snap

    reg.add_get(path, _handle)
