"""Zdieľaný kontrakt cieleného obnovenia a boostu (`surebet-refresh/1`, `surebet-boost/2`, C4).

Jednotná logika pre natívne `wire.serve()` aj CDP bránu (`cdp_gateway/gateway.py`):
  - Revalidácia pred publikáciou (`POST /odds/v1/refresh`) s ohraničeným `deadline_ms` a koreláciou `candidate_id`.
  - Skratka `fresh_enough` platí LEN ak neexistuje `force_fresh=True` ani `anomaly_reasons` A súčasne sú
    všetky požadované `market_ids` (a `selection_ids`) čerstvo potvrdené dôveryhodným `confirmed_at`.
  - In-flight deduplikácia súbežných požiadaviek na rovnaký `(bookmaker, fixture_id)`.
  - Anti-loop cooldown a podiel `hot_share`, bez obchádzania rozpočtu, `ACCESS-STOP` ani `BLOCKED`.
  - Úspešná odpoveď musí obsahovať skutočne potvrdené pozorovania pre požadované trhy/výbery.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from .contract import OPEN, Fixture, Market, market_confirmation_trusted, market_confirmed_at

BOOST_SCHEMA = "surebet-boost/2"
REFRESH_SCHEMA = "surebet-refresh/1"
REFRESH_RESULT_SCHEMA = "surebet-refresh-result/1"

STATUS_REFRESHED = "refreshed"
STATUS_FRESH_ENOUGH = "fresh_enough"
STATUS_TIMEOUT = "timeout"
STATUS_RATE_LIMITED = "rate_limited"
STATUS_SOURCE_UNAVAILABLE = "source_unavailable"
STATUS_UNSUPPORTED = "unsupported"
STATUS_NOT_FOUND = "not_found"
STATUS_COOLDOWN = "cooldown"
STATUS_ERROR = "error"

VALID_REFRESH_STATUSES = frozenset((
    STATUS_REFRESHED, STATUS_FRESH_ENOUGH, STATUS_TIMEOUT, STATUS_RATE_LIMITED,
    STATUS_SOURCE_UNAVAILABLE, STATUS_UNSUPPORTED, STATUS_NOT_FOUND, STATUS_COOLDOWN, STATUS_ERROR,
))

DEFAULT_DEADLINE_MS = 4000
MAX_DEADLINE_MS = 30_000
DEFAULT_MAX_CONFIRMED_AGE_SEC = 15.0
DEFAULT_COOLDOWN_SEC = 15.0


@dataclass(frozen=True)
class BoostItem:
    fixture_id: str
    market_ids: tuple[str, ...] = ()
    priority: str = "normal"
    reason: str = "scanner_interest"
    ttl_sec: float = 120.0
    candidate_id: str | None = None


def _is_finite_num(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    try:
        return math.isfinite(val)
    except OverflowError:
        return False


def parse_boost_payload(body: Mapping[str, Any], *, max_ids: int = 200) -> tuple[str, list[str], list[BoostItem]]:
    """Prijíma pôvodný tvar `{"bookmaker", "fixtures"}` aj rozšírený `surebet-boost/2` s `items`."""
    if not isinstance(body, Mapping):
        raise ValueError("boost body musí byť JSON objekt")
    book = body.get("bookmaker")
    if not isinstance(book, str) or not book.strip():
        raise ValueError("chýba bookmaker")
    ids_raw = body.get("fixtures")
    items_raw = body.get("items")
    ids: list[str] = []
    seen: set[str] = set()
    items: list[BoostItem] = []

    if ids_raw is not None:
        if not isinstance(ids_raw, list) or not all(isinstance(x, str) and x for x in ids_raw):
            raise ValueError("fixtures musí byť zoznam neprázdnych reťazcov")
        for fid in ids_raw:
            if fid not in seen and len(ids) < max_ids:
                seen.add(fid)
                ids.append(fid)

    if items_raw is not None:
        if not isinstance(items_raw, list):
            raise ValueError("items musí byť zoznam")
        for row in items_raw:
            if not isinstance(row, Mapping):
                raise ValueError("položka items musí byť objekt")
            fid = row.get("fixture_id")
            if not isinstance(fid, str) or not fid:
                raise ValueError("položka items musí mať fixture_id")
            mids_raw = row.get("market_ids") or ()
            if not isinstance(mids_raw, list) and not isinstance(mids_raw, tuple):
                raise ValueError("market_ids musí byť zoznam")
            mids = tuple(str(m) for m in mids_raw if isinstance(m, str) and m)
            ttl = row.get("ttl_sec", 120.0)
            if not _is_finite_num(ttl) or ttl <= 0:
                raise ValueError("ttl_sec musí byť kladné číslo")
            if fid not in seen and len(ids) < max_ids:
                seen.add(fid)
                ids.append(fid)
            if len(items) < max_ids:
                items.append(BoostItem(
                    fixture_id=fid,
                    market_ids=mids,
                    priority=str(row.get("priority") or "normal"),
                    reason=str(row.get("reason") or "scanner_interest"),
                    ttl_sec=float(ttl),
                    candidate_id=str(row["candidate_id"]) if row.get("candidate_id") else None,
                ))

    if not ids and not items:
        raise ValueError("chýbajú fixtures alebo items")
    if not items:
        items = [BoostItem(fixture_id=fid) for fid in ids]
    return book.strip(), ids, items


@dataclass(frozen=True)
class RefreshRequest:
    bookmaker: str
    fixture_id: str
    request_id: str = field(default_factory=lambda: "req_" + uuid.uuid4().hex[:12])
    candidate_id: str | None = None
    market_ids: tuple[str, ...] = ()
    selection_ids: tuple[str, ...] = ()
    priority: str = "publish_verify"
    reason: str = "pre_publish_revalidation"
    deadline_ms: int = DEFAULT_DEADLINE_MS
    max_confirmed_age_sec: float = DEFAULT_MAX_CONFIRMED_AGE_SEC
    force_fresh: bool = False
    anomaly_reasons: tuple[str, ...] = ()

    @property
    def requires_new_source_confirmation(self) -> bool:
        """True, ak anomália alebo `force_fresh` zakazujú použiť skratku `fresh_enough`."""
        return self.force_fresh or bool(self.anomaly_reasons)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": REFRESH_SCHEMA,
            "request_id": self.request_id,
            "candidate_id": self.candidate_id,
            "bookmaker": self.bookmaker,
            "fixture_id": self.fixture_id,
            "market_ids": list(self.market_ids),
            "selection_ids": list(self.selection_ids),
            "priority": self.priority,
            "reason": self.reason,
            "deadline_ms": self.deadline_ms,
            "max_confirmed_age_sec": self.max_confirmed_age_sec,
            "force_fresh": self.force_fresh,
            "anomaly_reasons": list(self.anomaly_reasons),
        }

    @classmethod
    def from_json(cls, body: Mapping[str, Any]) -> "RefreshRequest":
        if not isinstance(body, Mapping):
            raise ValueError("refresh body musí byť JSON objekt")
        schema = body.get("schema")
        if schema is not None and schema != REFRESH_SCHEMA:
            raise ValueError(f"nepodporovaná schéma {schema!r}")
        book = body.get("bookmaker")
        fid = body.get("fixture_id")
        if not isinstance(book, str) or not book.strip():
            raise ValueError("chýba bookmaker")
        if not isinstance(fid, str) or not fid.strip():
            raise ValueError("chýba fixture_id")
        mids = body.get("market_ids") or ()
        sids = body.get("selection_ids") or ()
        anoms = body.get("anomaly_reasons") or ()
        for label, seq in (("market_ids", mids), ("selection_ids", sids), ("anomaly_reasons", anoms)):
            if not isinstance(seq, (list, tuple)) or not all(isinstance(x, str) and x for x in seq):
                raise ValueError(f"{label} musí byť zoznam neprázdnych reťazcov")
        deadline_ms = body.get("deadline_ms", DEFAULT_DEADLINE_MS)
        if isinstance(deadline_ms, bool) or not isinstance(deadline_ms, int) or not 100 <= deadline_ms <= MAX_DEADLINE_MS:
            raise ValueError(f"deadline_ms musí byť celé číslo v [100, {MAX_DEADLINE_MS}]")
        max_age = body.get("max_confirmed_age_sec", DEFAULT_MAX_CONFIRMED_AGE_SEC)
        if not _is_finite_num(max_age) or max_age < 0:
            raise ValueError("max_confirmed_age_sec musí byť nezáporné konečné číslo")
        req_id = body.get("request_id")
        if req_id is not None and (not isinstance(req_id, str) or not req_id.strip()):
            raise ValueError("request_id musí byť neprázdny reťazec")
        cand_id = body.get("candidate_id")
        if cand_id is not None and not isinstance(cand_id, str):
            raise ValueError("candidate_id musí byť reťazec alebo null")
        return cls(
            bookmaker=book.strip(),
            fixture_id=fid.strip(),
            request_id=req_id.strip() if req_id else "req_" + uuid.uuid4().hex[:12],
            candidate_id=cand_id,
            market_ids=tuple(mids),
            selection_ids=tuple(sids),
            priority=str(body.get("priority") or "publish_verify"),
            reason=str(body.get("reason") or "pre_publish_revalidation"),
            deadline_ms=deadline_ms,
            max_confirmed_age_sec=float(max_age),
            force_fresh=bool(body.get("force_fresh", False)),
            anomaly_reasons=tuple(anoms),
        )


@dataclass(frozen=True)
class RefreshResult:
    request_id: str
    candidate_id: str | None
    bookmaker: str
    fixture_id: str
    status: str
    source_state: str = "HEALTHY"
    deduplicated: bool = False
    elapsed_ms: int = 0
    fixture_confirmed_at: float | None = None
    markets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    matched_requested_markets: bool = False
    matched_requested_selections: bool = False
    error: str | None = None
    schema: str = REFRESH_RESULT_SCHEMA

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_REFRESHED, STATUS_FRESH_ENOUGH)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "request_id": self.request_id,
            "candidate_id": self.candidate_id,
            "bookmaker": self.bookmaker,
            "fixture_id": self.fixture_id,
            "status": self.status,
            "source_state": self.source_state,
            "deduplicated": self.deduplicated,
            "elapsed_ms": self.elapsed_ms,
            "fixture_confirmed_at": self.fixture_confirmed_at,
            "markets": {k: dict(v) for k, v in self.markets.items()},
            "matched_requested_markets": self.matched_requested_markets,
            "matched_requested_selections": self.matched_requested_selections,
            "error": self.error,
        }

    @classmethod
    def from_json(cls, body: Mapping[str, Any]) -> "RefreshResult":
        if not isinstance(body, Mapping):
            return cls(request_id="", candidate_id=None, bookmaker="", fixture_id="",
                       status=STATUS_ERROR, source_state="UNKNOWN", error="malformed_refresh_result")
        status = str(body.get("status") or STATUS_ERROR)
        if status not in VALID_REFRESH_STATUSES:
            status = STATUS_ERROR
        markets = body.get("markets") if isinstance(body.get("markets"), Mapping) else {}
        raw_elapsed = body.get("elapsed_ms")
        elapsed_ms = 0
        if raw_elapsed is not None and not isinstance(raw_elapsed, bool):
            try:
                f_el = float(raw_elapsed)
                if math.isfinite(f_el):
                    elapsed_ms = max(0, int(f_el))
            except (TypeError, ValueError, OverflowError):
                elapsed_ms = 0
        raw_confirmed = body.get("fixture_confirmed_at")
        confirmed_at = float(raw_confirmed) if _is_finite_num(raw_confirmed) else None
        return cls(
            request_id=str(body.get("request_id") or ""),
            candidate_id=body.get("candidate_id") if isinstance(body.get("candidate_id"), str) else None,
            bookmaker=str(body.get("bookmaker") or ""),
            fixture_id=str(body.get("fixture_id") or ""),
            status=status,
            source_state=str(body.get("source_state") or "UNKNOWN"),
            deduplicated=bool(body.get("deduplicated", False)),
            elapsed_ms=elapsed_ms,
            fixture_confirmed_at=confirmed_at,
            markets={str(k): dict(v) for k, v in markets.items() if isinstance(v, Mapping)},
            matched_requested_markets=bool(body.get("matched_requested_markets", False)),
            matched_requested_selections=bool(body.get("matched_requested_selections", False)),
            error=str(body["error"]) if body.get("error") is not None else None,
        )


def extract_market_confirmations(fx: Fixture | None, *, market_ids: Iterable[str] = (),
                                 selection_ids: Iterable[str] = ()) -> tuple[dict[str, dict[str, Any]], bool, bool]:
    """Extrahuje potvrdenia požadovaných trhov a výberov zo snímky `Fixture`.

    Vracia `(markets_map, matched_markets, matched_selections)`.
    Každý trh nesie `confirmed_at`, `confirmation_trusted` a mapu `prices` pre `selection_id`.
    """
    if fx is None:
        return {}, False, False
    from .contract import selection_stamp
    want_m = set(market_ids) if market_ids else ()
    want_s = set(selection_ids) if selection_ids else ()
    out: dict[str, dict[str, Any]] = {}
    found_selections: set[str] = set()
    for m in fx.markets:
        if want_m and m.id not in want_m:
            continue
        at, provenance = market_confirmed_at(fx, m)
        trusted = market_confirmation_trusted(fx, m)
        prices: dict[str, float | None] = {}
        statuses: dict[str, str] = {}
        stamps = {}
        for s in m.selections:
            if not want_s or s.id in want_s:
                prices[s.id] = s.price
                statuses[s.id] = s.status
                if m.status == OPEN and s.offered:
                    found_selections.add(s.id)
                    if fx.status == OPEN and (stamp := selection_stamp(s)) is not None:
                        stamps[s.id] = stamp
        out[m.id] = {
            "confirmed_at": at,
            "confirmation_provenance": provenance,
            "confirmation_trusted": trusted,
            "status": m.status,
            "prices": prices,
            "selection_statuses": statuses,
            **({"selection_confirmed_at": stamps,
                "selection_roles": {s.id: s.role for s in m.selections if s.id in stamps}} if stamps else {}),
        }
    matched_markets = (want_m <= out.keys()) if want_m else bool(out)
    matched_selections = (want_s <= found_selections) if want_s else bool(out)
    return out, matched_markets, matched_selections


def fixture_satisfies_fresh_enough(fx: Fixture | None, req: RefreshRequest, now: float) -> bool:
    """True, len ak NIE JE vyžadované nové potvrdenie (`force_fresh`/anomália) a všetky požadované
    trhy/výbery majú dôveryhodný `confirmed_at` mladší než `req.max_confirmed_age_sec` A ZÁROVEŇ
    v rámci vlastnej efektívnej expirácie trhu (`max_age` trhu alebo zápasu) – potvrdenie za svojím
    TTL nie je „čerstvé“ ani keď spadá do vekového okna volajúceho."""
    if fx is None or fx.status != OPEN or fx.live or req.requires_new_source_confirmation:
        return False
    if fx.start is not None and fx.start <= now:
        return False        # spustený zápas nie je PREMATCH cieľ – skratka nesmie potvrdiť zastaranú cenu
    want_m = set(req.market_ids) if req.market_ids else ()
    want_s = set(req.selection_ids) if req.selection_ids else ()
    seen_m: set[str] | None = set() if want_m else None
    found_s: set[str] | None = set() if want_s else None
    has_any = False
    max_age_req = req.max_confirmed_age_sec
    fx_max_age = fx.max_age
    for m in fx.markets:
        if want_m and m.id not in want_m:
            continue
        has_any = True
        if seen_m is not None:
            seen_m.add(m.id)
        if m.status != OPEN or not market_confirmation_trusted(fx, m):
            return False
        at, _ = market_confirmed_at(fx, m)
        if at is None:
            return False
        age = now - at
        if not (0 <= age <= max_age_req):
            return False
        eff_age = m.max_age if m.max_age is not None else fx_max_age
        if not _is_finite_num(eff_age) or eff_age <= 0 or age > eff_age:
            return False
        if found_s is not None:
            for s in m.selections:
                if s.offered:
                    found_s.add(s.id)
    if not has_any:
        return False
    if want_m and not (want_m <= seen_m):
        return False
    if want_s and not (want_s <= found_s):
        return False
    return True


def call_adapter_refresh(adapter: Any, req: RefreshRequest) -> bool | RefreshResult:
    """Spätnokompatibilné volanie `adapter.refresh(...)` pre staré 1-argumentové aj nové rozhrania."""
    fn = getattr(adapter, "refresh", None)
    if fn is None:
        return False
    try:
        return fn(req.fixture_id, market_ids=req.market_ids or None,
                  deadline_ms=req.deadline_ms, force_fresh=req.requires_new_source_confirmation)
    except TypeError:
        return fn(req.fixture_id)


class RefreshCoordinator:
    """Zdieľaný koordinátor revalidácie (deduplikácia, cooldown, `fresh_enough`, ochrana pred slučkami)."""

    def __init__(self, *, clock: Callable[[], float] = time.time, cooldown_sec: float = DEFAULT_COOLDOWN_SEC):
        self._clock = clock
        self._cooldown_sec = float(cooldown_sec)
        self._lock = threading.Lock()
        self._inflight: dict[tuple, tuple[threading.Event, list[RefreshResult | None]]] = {}
        self._last_done: dict[tuple[str, str], float] = {}
        self._prune_ops = 0

    def execute(self, req: RefreshRequest, *,
                get_current: Callable[[], Fixture | None],
                get_source_state: Callable[[], tuple[str, bool]],
                perform_refresh: Callable[[RefreshRequest], tuple[str, Fixture | None, str | None] | None],
                wait_inflight: Callable[[threading.Event], bool] | None = None) -> RefreshResult:
        """Vykoná revalidáciu so zárukami C4.

        `get_source_state()` -> `(canonical_state, available_for_refresh)`.
        `perform_refresh(req)` -> `(status, updated_fixture, error)` alebo `None` pri vypršaní pred dispatchom.
        `wait_inflight(event)` čaká iba do vlastného termínu volajúceho, nie do termínu vlastníka.
        """
        t0 = self._clock()
        source_state, available = get_source_state()
        if not available:
            return RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=STATUS_SOURCE_UNAVAILABLE, source_state=source_state,
                elapsed_ms=int((self._clock() - t0) * 1000),
                error=f"source_unavailable:{source_state}",
            )

        if req.selection_ids and len(set(req.market_ids)) != 1:
            return RefreshResult(request_id=req.request_id, candidate_id=req.candidate_id,
                                 bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                                 status=STATUS_ERROR, source_state=source_state,
                                 error="selection_ids_require_one_market")

        current_fx = get_current()
        if fixture_satisfies_fresh_enough(current_fx, req, t0):
            m_map, ok_m, ok_s = extract_market_confirmations(
                current_fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
            return RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=STATUS_FRESH_ENOUGH, source_state=source_state,
                deduplicated=False, elapsed_ms=int((self._clock() - t0) * 1000),
                fixture_confirmed_at=current_fx.confirmed_at if current_fx else None,
                markets=m_map, matched_requested_markets=ok_m, matched_requested_selections=ok_s,
            )

        key = (req.bookmaker, req.fixture_id)
        proof_key = (key, tuple(sorted(req.market_ids)), tuple(sorted(req.selection_ids)),
                     req.requires_new_source_confirmation, req.max_confirmed_age_sec)
        # A forced Tipos request must reach the adapter: only the paid-turn queue
        # knows whether a shared Ext request is still waiting or already sent.
        if req.bookmaker == "Tipos" and req.requires_new_source_confirmation:
            proof_key += (object(),)
        wait_pair: tuple[threading.Event, list[RefreshResult | None]] | None = None
        is_owner = False
        with self._lock:
            existing = self._inflight.get(proof_key)
            if existing is not None:
                wait_pair = existing
            else:
                last_at = self._last_done.get(key)
                if last_at is not None and not req.requires_new_source_confirmation and self._cooldown_sec > 0:
                    if 0.0 <= (t0 - last_at) < self._cooldown_sec:
                        m_map, ok_m, ok_s = extract_market_confirmations(
                            current_fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
                        return RefreshResult(
                            request_id=req.request_id, candidate_id=req.candidate_id,
                            bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                            status=STATUS_COOLDOWN, source_state=source_state,
                            elapsed_ms=int((self._clock() - t0) * 1000),
                            fixture_confirmed_at=current_fx.confirmed_at if current_fx else None,
                            markets=m_map, matched_requested_markets=ok_m, matched_requested_selections=ok_s,
                            error="cooldown_active",
                        )
                    self._last_done.pop(key, None)
                wait_pair = (threading.Event(), [None])
                self._inflight[proof_key] = wait_pair
                is_owner = True

        if not is_owner:
            ev, box = wait_pair
            done = wait_inflight(ev) if wait_inflight else ev.wait(timeout=req.deadline_ms / 1000.0)
            elapsed = int((self._clock() - t0) * 1000)
            if not done or box[0] is None:
                return RefreshResult(
                    request_id=req.request_id, candidate_id=req.candidate_id,
                    bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                    status=STATUS_TIMEOUT, source_state=source_state,
                    deduplicated=True, elapsed_ms=elapsed, error="inflight_deadline_exceeded",
                )
            shared = box[0]
            return RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=shared.status, source_state=shared.source_state,
                deduplicated=True, elapsed_ms=elapsed,
                fixture_confirmed_at=shared.fixture_confirmed_at,
                markets=shared.markets,
                matched_requested_markets=shared.matched_requested_markets,
                matched_requested_selections=shared.matched_requested_selections,
                error=shared.error,
            )

        ev, box = wait_pair
        dispatched = True
        result: RefreshResult | None = None
        try:
            outcome = perform_refresh(req)
            if outcome is None:
                dispatched = False
                status, updated_fx, err = STATUS_TIMEOUT, None, "gateway_deadline_exceeded"
            else:
                status, updated_fx, err = outcome
            m_map, ok_m, ok_s = extract_market_confirmations(
                updated_fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
            if status == STATUS_REFRESHED and (not ok_m or not ok_s):
                status = STATUS_NOT_FOUND
                err = err or "requested_markets_or_selections_missing"
            result = RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=status, source_state=get_source_state()[0],
                deduplicated=False, elapsed_ms=int((self._clock() - t0) * 1000),
                fixture_confirmed_at=updated_fx.confirmed_at if updated_fx else None,
                markets=m_map, matched_requested_markets=ok_m, matched_requested_selections=ok_s,
                error=err,
            )
        except Exception as e:  # noqa: BLE001
            result = RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=STATUS_ERROR, source_state=get_source_state()[0],
                deduplicated=False, elapsed_ms=int((self._clock() - t0) * 1000),
                error=f"{type(e).__name__}: {e}",
            )
        finally:
            with self._lock:
                box[0] = result
                self._inflight.pop(proof_key, None)
                if dispatched and self._cooldown_sec > 0:
                    done_at = self._clock()
                    self._last_done.pop(key, None)
                    self._last_done[key] = done_at
                    cutoff = done_at - self._cooldown_sec
                    while self._last_done:
                        k0 = next(iter(self._last_done))
                        if self._last_done[k0] <= cutoff:
                            del self._last_done[k0]
                        else:
                            break
                    self._prune_ops += 1
                    if self._prune_ops >= 64 and len(self._last_done) > 32:
                        self._prune_ops = 0
                        stale = [k for k, ts in self._last_done.items() if ts <= cutoff]
                        for k in stale:
                            del self._last_done[k]
                ev.set()
        return result
