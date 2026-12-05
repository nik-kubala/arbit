"""End-to-end revalidácia kurzov príležitostí v Inspectore (C4 + C2 + C3).

Prepojenie arbitrážneho jadra -> Gateway `/odds/v1/refresh` -> kolektory -> prepočet:
- Stav príležitosti: `"detected"` | `"refreshing"` | `"confirmed"` | `"invalidated"`.
- Deduplikácia súbežných požiadaviek na rovnakú nohu `(bookmaker, fixture_id, market_ids)`.
- Prevencia slučiek: rovnaký cenový odtlačok príležitosti sa v cooldown okne (predvolene 15 s)
  nerevaliduje opakovane, pokiaľ si operátor alebo anomália nevyžiada `force=True`.
- Čerstvé kurzy (`fresh_enough`): ak sú všetky nohy potvrdené v rámci `publish_fresh_without_reval_sec`
  a nemajú cenovú anomáliu ani Nike `needs_revalidation` varovanie, revalidácia sa potvrdí bez
  zbytočnej sieťovej požiadavky.
- Vysoké ROI (>= 20 %): automaticky zapíše `odds_anomaly` záznam do zdieľaného `ReviewQueue`
  a vynúti čerstvú revalidáciu (`force_fresh=True`).
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from .. import consistency
from ..ingestion import contract, freshness, refresh as refresh_mod

log = logging.getLogger(__name__)

STATE_DETECTED = "detected"
STATE_REFRESHING = "refreshing"
STATE_CONFIRMED = "confirmed"
STATE_INVALIDATED = "invalidated"


@dataclass
class RevalidationRecord:
    opp_key: str
    status: str = STATE_DETECTED
    requested_at: float | None = None
    completed_at: float | None = None
    reason: str | None = None
    original_profit: float | None = None
    confirmed_profit: float | None = None
    fingerprint: str = ""
    force_fresh: bool = False
    high_roi_review_id: str | None = None
    legs: list[dict[str, Any]] = field(default_factory=list)
    attempts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "requested_at": self.requested_at,
            "completed_at": self.completed_at,
            "reason": self.reason,
            "original_profit": self.original_profit,
            "confirmed_profit": self.confirmed_profit,
            "force_fresh": self.force_fresh,
            "high_roi_review_id": self.high_roi_review_id,
            "attempts": self.attempts,
            "legs": list(self.legs),
        }


def _opp_fingerprint(opp_rec: dict[str, Any]) -> str:
    parts = [str(opp_rec.get("key") or "")]
    for leg in opp_rec.get("legs") or ():
        parts.append(
            f"{leg.get('bookmaker')}:{leg.get('fixture')}:{leg.get('market_id')}:"
            f"{leg.get('selection_id')}:{leg.get('price')}:{leg.get('updated')}"
        )
    return "|".join(parts)


class ArbRevalidator:
    """Asynchrónny aj synchrónny koordinátor revalidácie kurzov nad `Hub`."""

    def __init__(
        self,
        hub,
        *,
        clock: Callable[[], float] = time.time,
        policy: freshness.PrematchFreshnessPolicy | None = None,
        review_queue=None,
        cooldown_sec: float = 15.0,
        deadline_sec: float = 10.0,
        min_profit_pct: float = 0.0,
        max_workers: int = 4,
        auto_enabled: bool = True,
    ):
        self.hub = hub
        self._clock = clock
        self.policy = policy if policy is not None else freshness.PrematchFreshnessPolicy()
        self.review_queue = review_queue
        self.cooldown_sec = max(1.0, float(cooldown_sec))
        self.deadline_sec = max(1.0, float(deadline_sec))
        self.min_profit_pct = float(min_profit_pct)
        self.auto_enabled = bool(auto_enabled)

        self._lock = threading.Lock()
        self._records: dict[str, RevalidationRecord] = {}
        self._inflight_legs: dict[tuple[str, str, tuple[str, ...]], tuple[threading.Event, list[refresh_mod.RefreshResult | None]]] = {}
        self._inflight_opps: set[str] = set()
        self._stats = {
            "triggered": 0,
            "deduped_opp": 0,
            "deduped_leg": 0,
            "fresh_enough": 0,
            "confirmed": 0,
            "invalidated": 0,
            "high_roi_queued": 0,
            "refresh_calls": 0,
        }
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)), thread_name_prefix="arb-reval")
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._pool.shutdown(wait=False)

    def state_for(self, opp_key: str) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(opp_key)
            if rec is None:
                return RevalidationRecord(opp_key=opp_key, status=STATE_DETECTED).to_dict()
            return rec.to_dict()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            by_status = {STATE_DETECTED: 0, STATE_REFRESHING: 0, STATE_CONFIRMED: 0, STATE_INVALIDATED: 0}
            for r in self._records.values():
                by_status[r.status] = by_status.get(r.status, 0) + 1
            return {**self._stats, "by_status": by_status, "tracked": len(self._records)}

    def prune(self, active_keys: set[str]) -> None:
        with self._lock:
            for k in list(self._records):
                if k not in active_keys and k not in self._inflight_opps:
                    del self._records[k]

    def _needs_leg_revalidation(self, leg: dict[str, Any], now: float) -> bool:
        """Skontroluje, či má noha Nike `needs_revalidation`/`dc_1x2_warning` alebo chýba čerstvosť."""
        bk, src, fid, mid = leg.get("bookmaker"), leg.get("source"), leg.get("fixture"), leg.get("market_id")
        cur = self.hub.current_fixture(bk, src, fid, now, market_id=mid) if (bk and src and fid) else None
        if cur is None:
            return True
        fx = cur[0]
        m = next((x for x in fx.markets if x.id == mid), None) if mid else None
        if m is None:
            return True
        extra = m.extra if isinstance(m.extra, dict) else {}
        if extra.get("needs_revalidation") or extra.get("dc_1x2_warning") or extra.get("dc_1x2_contradiction"):
            return True
        if m.status != contract.OPEN:
            return True
        cat_raw = contract.market_confirmed_at(fx, m)
        cat = cat_raw[0] if isinstance(cat_raw, tuple) else cat_raw
        if cat is None:
            return True
        return (now - float(cat)) > self.policy.publish_fresh_without_reval_sec

    def _enqueue_high_roi_review(self, opp_rec: dict[str, Any], anom: consistency.PriceAnomalyReport, now: float) -> str | None:
        if self.review_queue is None or not anom.requires_review:
            return None
        legs = opp_rec.get("legs") or []
        ev = opp_rec.get("event") or {}
        first_bk = legs[0].get("bookmaker", "unknown") if legs else "unknown"
        dedup = f"high_roi|{opp_rec.get('key')}"
        try:
            rec = self.review_queue.submit(
                category="odds_anomaly",
                entity_type="opportunity",
                bookmaker=first_bk,
                source="inspector_revalidator",
                sport=str(ev.get("sport") or ""),
                competition=str(ev.get("league") or ""),
                native_identifiers={
                    "opportunity_key": opp_rec.get("key"),
                    "market": opp_rec.get("market"),
                    "legs": [
                        {
                            "bookmaker": l.get("bookmaker"),
                            "source": l.get("source"),
                            "fixture_id": l.get("fixture"),
                            "market_id": l.get("market_id"),
                            "selection_id": l.get("selection_id"),
                            "outcome": l.get("outcome"),
                            "price": l.get("price"),
                            "updated": l.get("updated"),
                        }
                        for l in legs
                    ],
                },
                raw_labels={
                    "event": f"{ev.get('home', '')} vs {ev.get('away', '')}".strip(),
                    "market": opp_rec.get("label") or opp_rec.get("market"),
                    "profit_pct": opp_rec.get("profit"),
                },
                reason=", ".join(anom.reasons),
                existing_evidence={"anomalies": anom.to_dict(), "settlement": opp_rec.get("settlement")},
                fixture_example={"event": ev, "profit": opp_rec.get("profit"), "observed_at": now},
                impact_score=90.0,
                dedup_key=dedup,
                now=now,
            )
            with self._lock:
                self._stats["high_roi_queued"] += 1
            return rec.get("proposal_id") if isinstance(rec, dict) else None
        except Exception:
            log.debug("zápis high-ROI anomálie do ReviewQueue zlyhal", exc_info=True)
            return None

    def trigger(self, opp_rec: dict[str, Any], sb=None, *, now: float | None = None, force: bool = False) -> dict[str, Any]:
        """Nehlásene naplánuje revalidáciu na pozadí (deduplikovaná, s prevenciou slučiek)."""
        t = self._clock() if now is None else float(now)
        opp_key = str(opp_rec.get("key") or "")
        if not opp_key or opp_rec.get("live"):
            return self.state_for(opp_key)
        fp = _opp_fingerprint(opp_rec)
        with self._lock:
            if opp_key in self._inflight_opps:
                self._stats["deduped_opp"] += 1
                return self._records[opp_key].to_dict()
            prev = self._records.get(opp_key)
            if (
                not force
                and prev is not None
                and prev.fingerprint == fp
                and prev.completed_at is not None
                and (t - prev.completed_at) < self.cooldown_sec
            ):
                self._stats["deduped_opp"] += 1
                return prev.to_dict()
            if self._closed or (not self.auto_enabled and not force):
                rec = prev or RevalidationRecord(opp_key=opp_key, status=STATE_DETECTED, original_profit=opp_rec.get("profit"))
                self._records[opp_key] = rec
                return rec.to_dict()
            rec = RevalidationRecord(
                opp_key=opp_key,
                status=STATE_REFRESHING,
                requested_at=t,
                original_profit=opp_rec.get("profit"),
                fingerprint=fp,
                attempts=(prev.attempts + 1) if prev else 1,
            )
            self._records[opp_key] = rec
            self._inflight_opps.add(opp_key)
            self._stats["triggered"] += 1

        opp_copy = dict(opp_rec, legs=[dict(l) for l in (opp_rec.get("legs") or ())])
        self._pool.submit(self._run_job, opp_copy, sb, t, force)
        return rec.to_dict()

    def revalidate_sync(self, opp_rec: dict[str, Any], sb=None, *, now: float | None = None,
                        force: bool = False) -> dict[str, Any]:
        """Synchrónna revalidácia (pre manuálne tlačidlo v UI aj deterministické testy)."""
        t = self._clock() if now is None else float(now)
        opp_key = str(opp_rec.get("key") or "")
        fp = _opp_fingerprint(opp_rec)
        with self._lock:
            prev = self._records.get(opp_key)
            if (
                not force
                and prev is not None
                and prev.fingerprint == fp
                and prev.completed_at is not None
                and (t - prev.completed_at) < self.cooldown_sec
            ):
                self._stats["deduped_opp"] += 1
                return prev.to_dict()
            rec = RevalidationRecord(
                opp_key=opp_key,
                status=STATE_REFRESHING,
                requested_at=t,
                original_profit=opp_rec.get("profit"),
                fingerprint=fp,
                attempts=(prev.attempts + 1) if prev else 1,
            )
            self._records[opp_key] = rec
            self._inflight_opps.add(opp_key)
            self._stats["triggered"] += 1
        return self._run_job(opp_rec, sb, t, force)

    def _call_leg_refresh(self, bookmaker: str, source: str, req: refresh_mod.RefreshRequest) -> refresh_mod.RefreshResult:
        """Koaleskuje súbežné refresh požiadavky na tú istú nohu naprieč vláknami/príležitosťami."""
        key = (bookmaker.lower(), req.fixture_id, tuple(sorted(req.market_ids)))
        leader = False
        with self._lock:
            existing = self._inflight_legs.get(key)
            if existing is not None:
                ev, box = existing
                self._stats["deduped_leg"] += 1
            else:
                ev = threading.Event()
                box = [None]
                self._inflight_legs[key] = (ev, box)
                self._stats["refresh_calls"] += 1
                leader = True
        if not leader:
            ev.wait(timeout=self.deadline_sec + 1.0)
            return box[0] or refresh_mod.RefreshResult(
                request_id=req.request_id,
                candidate_id=req.candidate_id,
                bookmaker=bookmaker,
                fixture_id=req.fixture_id,
                status=refresh_mod.STATUS_TIMEOUT,
                error="coalesced_wait_timeout",
            )
        try:
            res = self.hub.refresh_market(bookmaker, source, req)
            box[0] = res
            return res
        finally:
            ev.set()
            with self._lock:
                self._inflight_legs.pop(key, None)

    def _run_job(self, opp_rec: dict[str, Any], sb, started_at: float, force: bool) -> dict[str, Any]:
        opp_key = str(opp_rec.get("key") or "")
        legs = list(opp_rec.get("legs") or ())
        try:
            anom = consistency.evaluate_price_anomalies(sb, now=started_at, policy=self.policy) if sb is not None else self._anom_from_rec(opp_rec)
            review_id = self._enqueue_high_roi_review(opp_rec, anom, started_at)
            force_fresh = bool(force or anom.requires_recheck)
            profit_pct = float(opp_rec.get("profit") or 0.0)
            age_limit = self.policy.publish_age_limit(profit_pct)

            # 1. Zisti, ktoré nohy potrebujú refresh (čerstvé nohy bez anomálie šetria rozpočet)
            leg_statuses: list[dict[str, Any]] = []
            to_refresh: list[dict[str, Any]] = []
            for leg in legs:
                needs = force_fresh or self._needs_leg_revalidation(leg, started_at)
                if needs:
                    to_refresh.append(leg)
                else:
                    leg_statuses.append({
                        "bookmaker": leg.get("bookmaker"),
                        "fixture_id": leg.get("fixture"),
                        "market_id": leg.get("market_id"),
                        "status": refresh_mod.STATUS_FRESH_ENOUGH,
                        "price": leg.get("price"),
                        "confirmed_at": leg.get("updated"),
                    })

            if not to_refresh:
                now_done = self._clock()
                with self._lock:
                    self._stats["fresh_enough"] += 1
                    self._stats["confirmed"] += 1
                    rec = self._records[opp_key]
                    rec.status = STATE_CONFIRMED
                    rec.completed_at = now_done
                    rec.reason = "fresh_enough"
                    rec.confirmed_profit = round(profit_pct, 3)
                    rec.force_fresh = force_fresh
                    rec.high_roi_review_id = review_id
                    rec.legs = leg_statuses
                    return rec.to_dict()

            # 2. Spusti prioritný refresh cez Gateway / kolektory pre potrebné nohy
            refresh_reason = (
                "high_profit_recheck"
                if profit_pct >= self.policy.high_profit_threshold_pct
                else "surebet_verify"
            )
            refresh_results: dict[tuple[str, str], refresh_mod.RefreshResult] = {}
            for leg in to_refresh:
                bk = str(leg.get("bookmaker") or "")
                src = str(leg.get("source") or "")
                fid = str(leg.get("fixture") or "")
                mid = leg.get("market_id")
                sid = leg.get("selection_id")
                req = refresh_mod.RefreshRequest(
                    bookmaker=bk,
                    fixture_id=fid,
                    candidate_id=opp_key,
                    market_ids=(str(mid),) if mid else (),
                    selection_ids=(str(sid),) if sid else (),
                    reason=refresh_reason,
                    deadline_ms=int(self.deadline_sec * 1000),
                    max_confirmed_age_sec=age_limit,
                    force_fresh=force_fresh,
                    anomaly_reasons=tuple(anom.reasons) if anom else (),
                )
                refresh_results[(bk, fid)] = self._call_leg_refresh(bk, src, req)

            # 3. Prepočítaj príležitosť z novopotvrdených kurzov v Hub._stores
            now_done = self._clock()
            refreshed_prices: list[float] = []
            failure_reason: str | None = None
            leg_statuses = []

            for leg in legs:
                bk = str(leg.get("bookmaker") or "")
                src = str(leg.get("source") or "")
                fid = str(leg.get("fixture") or "")
                mid = leg.get("market_id")
                sid = leg.get("selection_id")
                rres = refresh_results.get((bk, fid))
                if rres is not None and not rres.ok:
                    failure_reason = failure_reason or f"{bk}:{rres.status}"
                    leg_statuses.append({
                        "bookmaker": bk, "fixture_id": fid, "market_id": mid,
                        "status": rres.status, "error": rres.error, "price": leg.get("price"),
                    })
                    continue

                cur = self.hub.current_fixture(bk, src, fid, now_done, market_id=mid) if src else None
                fx = cur[0] if cur else None
                m = next((x for x in fx.markets if x.id == mid), None) if (fx and mid) else None
                s = next((x for x in m.selections if x.id == sid), None) if (m and sid) else None
                if fx is None or m is None or s is None:
                    failure_reason = failure_reason or f"{bk}:selection_removed"
                    leg_statuses.append({
                        "bookmaker": bk, "fixture_id": fid, "market_id": mid,
                        "status": "selection_removed", "price": None,
                    })
                    continue
                if m.status != contract.OPEN or s.status != contract.OPEN or s.price is None or s.price <= 1.0:
                    failure_reason = failure_reason or f"{bk}:market_suspended"
                    leg_statuses.append({
                        "bookmaker": bk, "fixture_id": fid, "market_id": mid,
                        "status": "market_suspended", "price": s.price,
                    })
                    continue
                cat_raw = contract.market_confirmed_at(fx, m)
                cat = cat_raw[0] if isinstance(cat_raw, tuple) else cat_raw
                if cat is None or (now_done - float(cat)) > age_limit:
                    failure_reason = failure_reason or f"{bk}:stale_after_refresh"
                    leg_statuses.append({
                        "bookmaker": bk, "fixture_id": fid, "market_id": mid,
                        "status": "stale_after_refresh", "price": s.price, "confirmed_at": cat,
                    })
                    continue
                refreshed_prices.append(float(s.price))
                leg_statuses.append({
                    "bookmaker": bk, "fixture_id": fid, "market_id": mid,
                    "status": rres.status if rres is not None else refresh_mod.STATUS_FRESH_ENOUGH,
                    "price": float(s.price), "confirmed_at": cat,
                })

            confirmed_profit: float | None = None
            if failure_reason is None and len(refreshed_prices) == len(legs) and len(refreshed_prices) >= 2:
                inv = sum(1.0 / p for p in refreshed_prices)
                confirmed_profit = round(((1.0 / inv) - 1.0) * 100.0, 3) if inv > 0 else -100.0
                if confirmed_profit < self.min_profit_pct:
                    failure_reason = f"profit_dropped:{confirmed_profit:.2f}%"

            with self._lock:
                rec = self._records[opp_key]
                rec.completed_at = now_done
                rec.force_fresh = force_fresh
                rec.high_roi_review_id = review_id
                rec.legs = leg_statuses
                rec.confirmed_profit = confirmed_profit
                if failure_reason is None:
                    rec.status = STATE_CONFIRMED
                    rec.reason = "refreshed"
                    self._stats["confirmed"] += 1
                else:
                    rec.status = STATE_INVALIDATED
                    rec.reason = failure_reason
                    self._stats["invalidated"] += 1
                return rec.to_dict()
        except Exception as e:
            log.debug("revalidácia príležitosti %s zlyhala", opp_key, exc_info=True)
            with self._lock:
                rec = self._records[opp_key]
                rec.status = STATE_INVALIDATED
                rec.completed_at = self._clock()
                rec.reason = f"error:{type(e).__name__}"
                self._stats["invalidated"] += 1
                return rec.to_dict()
        finally:
            with self._lock:
                self._inflight_opps.discard(opp_key)

    def _anom_from_rec(self, opp_rec: dict[str, Any]) -> consistency.PriceAnomalyReport:
        profit = float(opp_rec.get("profit") or 0.0)
        reasons: list[str] = []
        requires_recheck = False
        requires_review = False
        if self.policy.requires_high_roi_review(profit):
            reasons.append("high_roi_review")
            requires_recheck = True
            requires_review = True
        elif self.policy.requires_high_profit_recheck(profit):
            reasons.append("high_profit_recheck")
            requires_recheck = True
        return consistency.PriceAnomalyReport(
            requires_recheck=requires_recheck,
            requires_review=requires_review,
            reasons=tuple(reasons),
        )
