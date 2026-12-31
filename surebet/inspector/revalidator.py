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
import math
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from .. import config, consistency
from ..arbitrage import allocation_presentation
from ..ingestion import contract, freshness, refresh as refresh_mod

log = logging.getLogger(__name__)

STATE_DETECTED = "detected"
STATE_REFRESHING = "refreshing"
STATE_CONFIRMED = "confirmed"
STATE_ESTIMATED = "estimated"
STATE_INVALIDATED = "invalidated"


@dataclass(frozen=True, slots=True)
class _Occurrence:
    reason: str
    seq: int
    detected_at: float


class _WithOccurrences(dict):
    """Väzba správy a výsledku C4 iba v RAM, mimo JSON a cenového odtlačku."""
    __slots__ = ("occurrences",)

    def __init__(self, data, occurrences):
        super().__init__(data)
        self.occurrences = occurrences


def _occurrences(row):
    return getattr(row.get("anomalies"), "occurrences", frozenset())


def _bind_anomalies(row, previous, seq, now):
    # Každý dôvod trvá len cez neprerušenú postupnosť prijatých vstupov.
    # Pri úbytku ostávajú platné dôkazy ostatných dôvodov.
    report = row["anomalies"]
    prior = {o.reason: o for o in _occurrences(previous)} if previous else {}
    occurrences = frozenset(prior.get(reason) or _Occurrence(reason, seq, now)
                            for reason in report["reasons"])
    row["anomalies"] = _WithOccurrences(report, occurrences)


@dataclass
class _SharedRefresh:
    occurrences: frozenset[_Occurrence]
    result: refresh_mod.RefreshResult | None = None


@dataclass
class RevalidationRecord:
    opp_key: str
    status: str = STATE_DETECTED
    requested_at: float | None = None
    completed_at: float | None = None
    reason: str | None = None
    original_profit: float | None = None
    confirmed_profit: float | None = None
    episode_since: float | None = None
    estimated_profit: float | None = None
    quotes_fresh: bool = False
    guarantee_verified: bool = False
    fingerprint: str = ""
    force_fresh: bool = False
    high_roi_review_id: str | None = None
    legs: list[dict[str, Any]] = field(default_factory=list)
    allocation: dict[str, Any] | None = None
    total_stake: float | None = None
    stake_round: float = 0.0
    attempts: int = 0
    generation: int = 0
    run_id: str | None = None
    worker_id: int | None = None
    timings: dict[str, Any] | None = None
    requested_mono: float | None = None
    dispatched_mono: float | None = None
    dispatched_at: float | None = None
    occurrences: frozenset[_Occurrence] = frozenset()

    def to_dict(self) -> dict[str, Any]:
        data = {
            "opp_key": self.opp_key,
            "key": self.opp_key,
            "status": self.status,
            "requested_at": self.requested_at,
            "completed_at": self.completed_at,
            "reason": self.reason,
            "original_profit": self.original_profit,
            "confirmed_profit": self.confirmed_profit,
            "episode_since": self.episode_since,
            "estimated_profit": self.estimated_profit,
            "quotes_fresh": self.quotes_fresh,
            "guarantee_verified": self.guarantee_verified,
            "fingerprint": self.fingerprint,
            "force_fresh": self.force_fresh,
            "high_roi_review_id": self.high_roi_review_id,
            "attempts": self.attempts,
            "generation": self.generation,
            "run_id": self.run_id,
            "worker_id": self.worker_id,
            "legs": list(self.legs),
            "allocation": self.allocation,
            "timings": self.timings,
        }
        return _WithOccurrences(data, self.occurrences) if self.occurrences else data


def _opp_fingerprint(opp_rec: dict[str, Any]) -> str:
    parts = [str(opp_rec.get("key") or ""), str(opp_rec.get("budget", opp_rec.get("stake")))]
    tiers = opp_rec.get("settlement_tiers")
    if tiers:
        parts.extend((str(opp_rec.get("settlement")), tiers["completed"]))
    for leg in opp_rec.get("legs") or ():
        parts.append(
            f"{leg.get('bookmaker')}:{leg.get('fixture')}:{leg.get('market_id')}:"
            f"{leg.get('selection_id')}:{leg.get('price')}:{leg.get('updated')}"
        )
    return "|".join(parts)


def _num(v):
    return float(v) if (isinstance(v, (int, float)) and not isinstance(v, bool)
                        and math.isfinite(float(v))) else None


def _selection_confirmed_at(selection, market, leg, result, started, now, cat, updated):
    """The store and a mandatory refresh must independently prove the selected offer."""
    stamp = contract.selection_stamp(selection)
    if (stamp is None or cat is None or updated is None or not max(cat, updated) <= stamp <= now
            or leg.get("native_role", selection.role) != selection.role
            or sum(s.id == selection.id for s in market.selections) != 1):
        return None
    if result is None:
        return stamp
    if (result.status != refresh_mod.STATUS_REFRESHED or result.bookmaker != leg["bookmaker"]
            or result.fixture_id != leg["fixture"] or stamp < started
            or not isinstance(result.markets, Mapping)):
        return None
    ack = result.markets.get(market.id)
    if not isinstance(ack, Mapping) or ack.get("status") != contract.OPEN or ack.get("confirmation_trusted") is not True:
        return None
    sid = selection.id
    for field in ("prices", "selection_statuses", "selection_roles", "selection_confirmed_at"):
        if not isinstance(ack.get(field), Mapping) or sid not in ack[field]:
            return None
    price, received = ack["prices"][sid], _num(ack["selection_confirmed_at"][sid])
    if (not contract.valid_price(price) or price != selection.price or ack["selection_statuses"][sid] != contract.OPEN
            or ack["selection_roles"][sid] != selection.role or received != stamp):
        return None
    return stamp


def _leg_key(leg: dict, fixture_key: str) -> tuple:
    return (leg.get("bookmaker"), leg.get(fixture_key) or leg.get("fixture_id") or leg.get("fixture"),
            leg.get("market_id"), leg.get("selection_id"))


def _proof_matches(row, rv):
    fp = rv.get("fingerprint")
    if (row.get("anomalies") or {}).get("reasons"):
        required = _occurrences(row)
        if not required or not required.issubset(getattr(rv, "occurrences", ())):
            return False
        if rv.get("status") in (STATE_CONFIRMED, STATE_ESTIMATED):
            detected = max(o.detected_at for o in required)
            requested, completed = _num(rv.get("requested_at")), _num(rv.get("completed_at"))
            if (rv.get("force_fresh") is not True or requested is None or requested < detected
                    or completed is None or not rv.get("legs")):
                return False
            # Čas trhu je spoločná podmienka. Presný ACK výberu navyše
            # kontrolujú publikácia a pilot; Telegram má aj cestu celého trhu.
            for proof in rv["legs"]:
                market = _num(proof.get("confirmed_at"))
                if (proof.get("status") != "refreshed" or market is None
                        or market <= detected or not requested <= market <= completed):
                    return False
    return _same_observation(row, rv, fp)


def _same_observation(row, rv, fp):
    if fp == _opp_fingerprint(row):
        return True
    # A refresh can reach the next scan before its callback. Accept only the
    # exact resulting snapshot, with the original detection fingerprint intact.
    legs, proofs = row.get("legs") or (), rv.get("legs") or ()
    if (not fp or rv.get("status") not in ("estimated", "confirmed") or not rv.get("quotes_fresh")
            or not legs or len(legs) != len(proofs) or row.get("live")
            or not row.get("active_since") or rv.get("episode_since") != row["active_since"]):
        return False
    detected = []
    for leg, proof in zip(legs, proofs):
        before, after = proof.get("detected_updated"), leg.get("updated")
        if (_num(before) is None or _num(after) is None or not 0 < before <= after
                or after != proof.get("confirmed_at") or after != proof.get("quote_updated_at")
                or proof.get("status") not in ("refreshed", "fresh_enough")
                or _leg_key(leg, "fixture") != _leg_key(proof, "fixture_id")
                or any(leg.get(k) != proof.get(k) for k in ("price", "outcome", "source"))):
            return False
        detected.append(dict(leg, updated=before))
    return fp == _opp_fingerprint(dict(row, legs=detected))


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
        total_stake: float | None = None,
        stake_round: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        parallel_legs: bool = True,
    ):
        self.hub = hub
        self._clock = clock
        self._monotonic = monotonic
        self.policy = policy if policy is not None else freshness.PrematchFreshnessPolicy()
        self.review_queue = review_queue
        self.cooldown_sec = max(1.0, float(cooldown_sec))
        self._total_stake = float(total_stake) if total_stake is not None else None
        self._stake_round = float(stake_round) if stake_round is not None else None
        self.deadline_sec = max(1.0, float(deadline_sec))
        self.min_profit_pct = float(min_profit_pct)
        self.auto_enabled = bool(auto_enabled)

        self._lock = threading.Condition(threading.RLock())
        self._records: dict[str, RevalidationRecord] = {}
        self._generations: dict[str, int] = {}
        self._inflight_legs: dict[tuple, tuple[threading.Event, _SharedRefresh, float]] = {}
        self._inflight_opps: dict[str, int] = {}
        self._transition_hook: Callable[[dict[str, Any]], None] | None = None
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
        workers = max(1, int(max_workers))
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="arb-reval")
        self._parallel_legs = bool(parallel_legs) and workers > 1
        self._leg_pool = (
            ThreadPoolExecutor(max_workers=min(12, max(6, workers * 2)), thread_name_prefix="arb-reval-leg")
            if self._parallel_legs else None
        )
        self._closed = threading.Event()

    def set_transition_hook(self, hook: Callable[[dict[str, Any]], None] | None) -> None:
        """Hook pre ArbSearch: po každom dokončenom prechode zavolá hook(record_dict)."""
        self._transition_hook = hook

    def close(self, wait: bool = True, timeout: float | None = None) -> None:
        """Zastaví príjem nových jobov a bezpečne ukončí/drainuje worker pool.
        Bounded wait (#9): ThreadPoolExecutor.shutdown nemá timeout param — čakáme na
        inflight joby s deadlineom cez lock condition, potom shutdown(wait=False)."""
        self._closed.set()
        if wait:
            deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
            with self._lock:
                while self._inflight_opps and (deadline is None or time.monotonic() < deadline):
                    self._lock.wait(timeout=0.05)
        self._pool.shutdown(wait=False)
        if self._leg_pool is not None:
            self._leg_pool.shutdown(wait=False)

    def _hub_snapshot(self, now: float):
        snap_fn = getattr(self.hub, "snapshot", None)
        return snap_fn(now) if callable(snap_fn) else nullcontext()

    def pilot_still_current(self, proofs, now):
        """Recheck native continuity and the offered price after a blocking broker call."""
        with self._hub_snapshot(now):
            for p in proofs:
                current = self.hub.current_fixture(p["bookmaker"], p["source"], p["fixture_id"], now,
                                                   market_id=p["market_id"])
                if not current or current[2] != p["continuity"] or (current[1] is not None and current[1] <= now):
                    return False
                fx = current[0]
                m = next((x for x in fx.markets if x.id == p["market_id"]), None)
                if fx.live or fx.status != contract.OPEN or not m or m.status != contract.OPEN:
                    return False
                s = next((x for x in m.selections if x.id == p["selection_id"]), None)
                if not s or not s.offered or s.price != p["price"] or s.role != p["native_role"]:
                    return False
                stamp = contract.selection_stamp(s)
                cat, _ = contract.market_confirmed_at(fx, m, strict=True)
                if (stamp is None or cat is None or not max(p["pilot_confirmed_at"], cat) <= stamp <= now
                        or now - cat > (m.max_age if m.max_age is not None else fx.max_age)):
                    return False
        return True

    def _next_generation(self, opp_key: str) -> int:
        with self._lock:
            gen = self._generations.get(opp_key, 0) + 1
            self._generations[opp_key] = gen
            return gen

    def _is_current(self, opp_key: str, generation: int) -> bool:
        with self._lock:
            return self._generations.get(opp_key, 0) == generation

    def _emit_transition(self, rec: RevalidationRecord) -> None:
        hook = self._transition_hook
        if hook is None:
            return
        try:
            hook(rec.to_dict())
        except Exception:
            log.debug("revalidation transition hook zlyhal", exc_info=True)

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
                    self._generations.pop(k, None)   # #9 bounded: generácie len pre tracked kľúče

    def _needs_leg_revalidation(self, leg: dict[str, Any], now: float, episode: float | None = None) -> bool:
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
        cat, _ = contract.market_confirmed_at(fx, m, strict=True)
        # A shortcut cannot prove a quote that Lane refuses as pre-episode.
        if episode is not None and cat is not None and cat < episode - self.policy.clock_ahead_sec:
            return True
        return self.policy.requires_fresh_confirmation(now - cat if cat is not None else None)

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

    def _in_cooldown(self, prev, row, fp, episode, now):
        if (prev is None or prev.completed_at is None or not 0 <= now - prev.completed_at < self.cooldown_sec
                or (prev.episode_since is not None and episode is not None and prev.episode_since != episode)):
            return False
        if prev.fingerprint == fp:
            return True
        # Nový signál zadržuje publikáciu, ale neskracuje cooldown tej istej ceny.
        if not _same_observation(row, prev.to_dict(), prev.fingerprint):
            return False
        profit = prev.confirmed_profit if prev.confirmed_profit is not None else prev.estimated_profit
        limit = self.policy.publish_age_limit(profit)
        return all(now - leg["confirmed_at"] < limit for leg in prev.legs)

    def trigger(self, opp_rec: dict[str, Any], sb=None, *, now: float | None = None, force: bool = False,
                run_id: str | None = None, worker_id: int | None = None) -> dict[str, Any]:
        """Naplanuje pozadovú revalidáciu. LIVE príležitosti sa nikdy automaticky nerevalidujú.
        Ak už beží job (aj manuálny), nový trigger sa dedupuje — nikdy neprepisuje záznam bežiaceho jobu."""
        t = self._clock() if now is None else float(now)
        opp_key = str(opp_rec.get("key") or "")
        if not opp_key or opp_rec.get("live"):
            return self.state_for(opp_key)
        fp = _opp_fingerprint(opp_rec)
        ep_tag = float(opp_rec["active_since"]) if isinstance(opp_rec.get("active_since"), (int, float)) and not isinstance(opp_rec.get("active_since"), bool) else None
        with self._lock:
            if opp_key in self._inflight_opps:
                self._stats["deduped_opp"] += 1
                rec = self._records.get(opp_key)
                return rec.to_dict() if rec is not None else RevalidationRecord(opp_key=opp_key, status=STATE_REFRESHING).to_dict()
            prev = self._records.get(opp_key)
            if not force and self._in_cooldown(prev, opp_rec, fp, ep_tag, t):
                self._stats["deduped_opp"] += 1
                return prev.to_dict()
            if self._closed.is_set() or (not self.auto_enabled and not force):
                rec = prev or RevalidationRecord(opp_key=opp_key, status=STATE_DETECTED, original_profit=opp_rec.get("profit"))
                self._records[opp_key] = rec
                return rec.to_dict()
            gen = self._generations.get(opp_key, 0) + 1
            self._generations[opp_key] = gen
            rec = RevalidationRecord(
                opp_key=opp_key,
                status=STATE_REFRESHING,
                occurrences=_occurrences(opp_rec),
                requested_at=t,
                original_profit=opp_rec.get("profit"),
                fingerprint=fp,
                episode_since=ep_tag,
                attempts=(prev.attempts + 1) if prev else 1,
                generation=gen,
                run_id=run_id,
                worker_id=worker_id,
                legs=list(prev.legs) if prev is not None else [],
                requested_mono=self._monotonic(),
            )
            self._records[opp_key] = rec
            self._inflight_opps[opp_key] = self._inflight_opps.get(opp_key, 0) + 1
            self._stats["triggered"] += 1
        opp_copy = dict(opp_rec, legs=[dict(l) for l in (opp_rec.get("legs") or ())])
        try:
            self._pool.submit(self._run_job, opp_copy, sb, t, force, gen, rec)
        except RuntimeError:
            with self._lock:
                self._inflight_opps[opp_key] = max(0, self._inflight_opps.get(opp_key, 1) - 1)
                if not self._inflight_opps[opp_key]:
                    self._inflight_opps.pop(opp_key, None)
                if self._records.get(opp_key) is rec:
                    self._records[opp_key] = prev if prev is not None else RevalidationRecord(
                        opp_key=opp_key, status=STATE_DETECTED, original_profit=opp_rec.get("profit"))
            return self._records[opp_key].to_dict()
        return rec.to_dict()

    def revalidate_sync(self, opp_rec: dict[str, Any], sb=None, *, now: float | None = None,
                        force: bool = False, run_id: str | None = None,
                        worker_id: int | None = None) -> dict[str, Any]:
        """Synchrónna revalidácia (manuálne tlačidlo / deterministické testy).
        LIVE príležitosti odmietne bez prechodu na invalidated (baseline #5): gateway/coordinátor
        live refresh nevedia dokázať, takže tlačidlo nesmie príležitosť zneplatniť.
        Súbežná pozadová revalidácia sa serializuje generáciou — manuálny job dostane novšiu
        generáciu a pozadový výsledok už nemôže prepísať jeho záznam."""
        t = self._clock() if now is None else float(now)
        opp_key = str(opp_rec.get("key") or "")
        if opp_rec.get("live"):
            return self.state_for(opp_key)
        if self._closed.is_set():
            return self.state_for(opp_key)
        fp = _opp_fingerprint(opp_rec)
        ep_tag = float(opp_rec["active_since"]) if isinstance(opp_rec.get("active_since"), (int, float)) and not isinstance(opp_rec.get("active_since"), bool) else None
        with self._lock:
            prev = self._records.get(opp_key)
            if (not force and opp_key not in self._inflight_opps
                    and self._in_cooldown(prev, opp_rec, fp, ep_tag, t)):
                self._stats["deduped_opp"] += 1
                return prev.to_dict()
            gen = self._generations.get(opp_key, 0) + 1
            self._generations[opp_key] = gen
            rec = RevalidationRecord(
                opp_key=opp_key,
                status=STATE_REFRESHING,
                occurrences=_occurrences(opp_rec),
                requested_at=t,
                original_profit=opp_rec.get("profit"),
                fingerprint=fp,
                episode_since=ep_tag,
                attempts=(prev.attempts + 1) if prev else 1,
                generation=gen,
                run_id=run_id,
                worker_id=worker_id,
                legs=list(prev.legs) if prev is not None else [],
                requested_mono=self._monotonic(),
            )
            self._records[opp_key] = rec
            self._inflight_opps[opp_key] = self._inflight_opps.get(opp_key, 0) + 1
            self._stats["triggered"] += 1
        return self._run_job(opp_rec, sb, t, force, gen, rec)

    def _call_leg_refresh(self, bookmaker: str, source: str, req: refresh_mod.RefreshRequest,
                          started_at: float | None = None, *,
                          record: RevalidationRecord | None = None) -> refresh_mod.RefreshResult:
        """Koaleskuje súbežné refresh požiadavky na tú istú nohu naprieč vláknami/príležitosťami.

        Zdieľanie je exaktné: kľúč kryje kompletný dôkazový vstup (zápas, presné trhy aj výbery,
        požiadavku nového potvrdenia vrátane anomálií a vekové okno). Požiadavka líšiaca sa hoc aj
        jedným výberom sa NIKDY nepripojí k výsledku cudzej – inak by sa potvrdilo niečo, čo sa
        neoverovalo. Čakateľ dostane kópiu výsledku so SVOJÍM request_id a `deduplicated=True`."""
        key = (bookmaker.lower(), source, req.fixture_id, tuple(sorted(req.market_ids)),
               tuple(sorted(req.selection_ids)), req.requires_new_source_confirmation, req.max_confirmed_age_sec)
        join_cutoff = float(started_at if started_at is not None else (getattr(req, "requested_at", 0.0) or 0.0))
        leader = False
        leader_at = join_cutoff
        with self._lock:
            occurrences = record.occurrences if record is not None else frozenset()
            existing = self._inflight_legs.get(key)
            if existing is not None:
                ev, box, leader_at = existing
                # #4: nesmie sa pripojiť k skoršiemu leaderovi, ktorého dôkaz predchádza náš cutoff
                if join_cutoff and leader_at < join_cutoff - 1e-9:
                    box = _SharedRefresh(occurrences)
                    ev = threading.Event()
                    entry = (ev, box, self._clock())
                    self._inflight_legs[key] = entry
                    leader = True
            else:
                ev = threading.Event()
                box = _SharedRefresh(occurrences)
                entry = (ev, box, self._clock())
                self._inflight_legs[key] = entry
                leader = True
            # Každý líder vrátane náhradníka volá Hub. Čakateľ sa iba pripojí.
            self._stats["refresh_calls" if leader else "deduped_leg"] += 1
        if not leader:
            ev.wait(timeout=self.deadline_sec + 1.0)
            shared = box.result
            if shared is None:
                return refresh_mod.RefreshResult(
                    request_id=req.request_id,
                    candidate_id=req.candidate_id,
                    bookmaker=bookmaker,
                    fixture_id=req.fixture_id,
                    status=refresh_mod.STATUS_TIMEOUT,
                    error="coalesced_wait_timeout",
                )
            # Líder môže patriť skoršiemu výskytu aj pri zhodných hodinách.
            # Výsledok pokrýva len výskyty overené na každej nohe.
            if record is not None and occurrences:
                with self._lock:
                    record.occurrences &= box.occurrences
            return replace(shared, request_id=req.request_id, candidate_id=req.candidate_id,
                            deduplicated=True)
        try:
            res = self.hub.refresh_market(bookmaker, source, req)
            # Followers replace the leader's request ID. Strip unbound evidence before sharing.
            if res.request_id != req.request_id or res.candidate_id != req.candidate_id:
                res = replace(res, markets={})
            box.result = res
            return res
        finally:
            with self._lock:      # #4: najprv odobrať inflight, až potom zobudiť čakateľov
                if self._inflight_legs.get(key) is entry:
                    self._inflight_legs.pop(key, None)
            ev.set()


    def _call_leg_refresh_timed(self, bookmaker: str, source: str, req: refresh_mod.RefreshRequest,
                                started_at: float | None = None, *,
                                record: RevalidationRecord | None = None) -> tuple[refresh_mod.RefreshResult, float | None, float]:
        """Timed wrapper: returns (result, collector_roundtrip_ms, leg_wait_ms).
        Leader: roundtrip = Inspector-measured hub call. Follower (deduplicated):
        roundtrip=None (upstream counted once on leader), wait = time on leader event."""
        t0 = self._monotonic()
        res = self._call_leg_refresh(bookmaker, source, req, started_at=started_at, record=record)
        ms = (self._monotonic() - t0) * 1000.0
        if res.deduplicated:
            return res, None, ms
        return res, ms, 0.0
    def _publish_allocation(self, leg_statuses: list[dict[str, Any]], total_stake: float | None = None,
                            opp_rec: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Allokácia výlučne z novo spočítaného kandidáta (čerstvé ceny z konzumentného store).
        Fail-closed: bez platného `allocation_presentation` výsledku žiadna allokácia.
        Market context (#1): per-leg canonical `leg_market(opp market, outcome)` + sport/
        settlement/klass kwargs — bez neho je payout_basis vždy legs_only a guarantee_safe False."""
        from ..arbitrage import leg_market
        opp_market = str((opp_rec or {}).get("market") or "")
        ev = (opp_rec or {}).get("event") or {}
        source = [{"outcome": ls.get("outcome"), "bookmaker": ls.get("bookmaker"), "price": ls.get("price"),
                   "market": leg_market(opp_market, str(ls.get("outcome") or "")) if opp_market else ""}
                  for ls in leg_statuses]
        total = float(total_stake or self._total_stake or config.TOTAL_STAKE)
        stake_round = float(self._stake_round if self._stake_round is not None else config.STAKE_ROUND)
        try:
            kwargs: dict[str, Any] = {}
            if opp_rec is not None:
                verdict = opp_rec.get("settlement")
                tiers = opp_rec.get("settlement_tiers")
                if verdict == "verified" and tiers is not None and tiers.get("completed") != "verified":
                    return None
                kwargs = {"sport": ev.get("sport"), "settlement": verdict,
                          "klass": opp_rec.get("klass"), "market": opp_market or None}
            try:
                alloc = allocation_presentation(source, total, round_to=stake_round,
                                                min_profit_pct=self.min_profit_pct, **kwargs)
            except TypeError:
                alloc = allocation_presentation(source, total, round_to=stake_round,
                                                min_profit_pct=self.min_profit_pct)
        except Exception:
            log.debug("allocation_presentation zlyhala", exc_info=True)
            return None
        if not isinstance(alloc, dict) or not alloc.get("valid"):
            return None
        for dst, src_leg in zip(alloc.get("legs") or (), leg_statuses):
            dst.update({"fixture": src_leg.get("fixture_id"), "market_id": src_leg.get("market_id"),
                        "selection_id": src_leg.get("selection_id"),
                        "confirmed_at": src_leg.get("confirmed_at"),
                        "quote_age_sec": src_leg.get("quote_age_sec"),
                        "updated": src_leg.get("quote_updated_at")})
        return alloc

    @staticmethod
    def _is_estimate_only_denial(allocation: dict[str, Any] | None, opp_rec: dict[str, Any]) -> bool:
        """True len keď je jediným dôvodom bezgarancie settlement unknown/unverified
        alebo provisional klass pri inak úplnom couvertnom tvare (nie legs_only).
        Incompatible / chýbajúce / iné triedy nikdy nie sú estimate."""
        if not isinstance(allocation, dict) or not allocation.get("valid"):
            return False
        if allocation.get("payout_basis") == "legs_only" or not allocation.get("states"):
            return False
        settlement = str(opp_rec.get("settlement") or allocation.get("settlement") or "")
        klass = str(opp_rec.get("klass") or allocation.get("klass") or "")
        if settlement == "incompatible":
            return False
        if klass == "confirmed" and settlement == "verified":
            return False
        if settlement in ("unverified", "unknown") and klass in ("confirmed", "provisional"):
            return True
        return settlement == "verified" and klass == "provisional"

    def _finish_record(self, rec: RevalidationRecord, generation: int, *, status: str, reason: str,
                       completed_at: float, force_fresh: bool, review_id, leg_statuses: list[dict[str, Any]],
                       confirmed_profit: float | None, allocation: dict[str, Any] | None,
                       fresh_enough: bool = False, estimated_profit: float | None = None,
                       quotes_fresh: bool = False, guarantee_verified: bool = False,
                       collector_roundtrip_ms: float | None = None) -> dict[str, Any]:
        """Zapíše výsledok len ak je job stále aktuálnou generáciou; inak vráti aktuálny záznam.
        Nikdy nevyrobí falošné potvrdenie pre starší/súbežný job (baseline #5)."""
        with self._lock:
            current_result = None
            if self._generations.get(rec.opp_key, 0) != generation:
                cur = self._records.get(rec.opp_key)
                current_result = cur.to_dict() if cur is not None else rec.to_dict()
                # Only a diagnostic copy may leave the generation fence.
                rec = replace(rec)
                status, reason = "superseded", "generation_superseded"
                confirmed_profit = estimated_profit = None
                quotes_fresh = guarantee_verified = False
            rec.completed_at = completed_at
            rec.force_fresh = force_fresh
            rec.high_roi_review_id = review_id
            rec.legs = leg_statuses
            rec.confirmed_profit = confirmed_profit
            rec.estimated_profit = estimated_profit
            rec.quotes_fresh = quotes_fresh
            rec.guarantee_verified = guarantee_verified
            rec.allocation = allocation if status in (STATE_CONFIRMED, STATE_ESTIMATED) else None
            rec.status = status
            rec.reason = reason
            self._stamp_timings(rec, leg_statuses, collector_override_ms=collector_roundtrip_ms)
            if status == STATE_CONFIRMED:
                if fresh_enough:
                    self._stats["fresh_enough"] += 1
                self._stats["confirmed"] += 1
            elif status == STATE_ESTIMATED:
                self._stats["estimated"] = self._stats.get("estimated", 0) + 1
            elif status == STATE_INVALIDATED:
                self._stats["invalidated"] += 1
            result = rec.to_dict()
        self._emit_transition(rec)
        return current_result if current_result is not None else result

    def _stamp_timings(self, rec: RevalidationRecord, leg_statuses: list[dict[str, Any]],
                       *, collector_override_ms: float | None = None) -> None:
        """Record timings from monotonic stamps + per-leg fields (already stamped).
        queue_wait = pool pickup - request; collector = critical-path wall roundtrip across
        parallel bookmaker branches (or sum when legs dispatch sequentially); total = completion - request."""
        now_m = self._monotonic()
        req_m = rec.requested_mono
        pool_wait = 0.0
        if req_m is not None and rec.dispatched_mono is not None:
            pool_wait = max(0.0, (rec.dispatched_mono - req_m) * 1000.0)
        if collector_override_ms is not None:
            collector = max(0.0, float(collector_override_ms))
        else:
            collector = 0.0
            for ls in leg_statuses:
                v = ls.get("collector_roundtrip_ms")
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    collector += float(v)
        total = None
        if req_m is not None:
            total = max(0.0, (now_m - req_m) * 1000.0)
        rec.timings = {
            "queue_wait_ms": round(pool_wait, 3) if req_m is not None else None,
            "collector_roundtrip_ms": round(collector, 3),
            "total_ms": round(total, 3) if total is not None else None,
            "requested_at": rec.requested_at,
            "dispatched_at": rec.dispatched_at,
            "completed_at": rec.completed_at,
        }

    def _repriced_roi_gate(self, profit_pct: float, leg_statuses: list[dict[str, Any]],
                           opp_rec: dict[str, Any], started_at: float, now_done: float,
                           review_id: str | None) -> tuple[bool, str | None]:
        """Post-reprice ROI gates shared by confirmed AND estimated paths: >=10 % ->
        high-profit publish window (15 s); >=20 % -> high-ROI review enqueue AND
        post-request confirmation (cat >= started_at). Returns (stale, review_id).
        Fail closed: missing/clock-skewed/stale cat stamps are stale, never masked by leg.updated."""
        high_roi = self.policy.requires_high_roi_review(profit_pct)
        if high_roi:
            extra_anom = self._anom_from_rec({**opp_rec, "profit": profit_pct})
            review_id = self._enqueue_high_roi_review(opp_rec, extra_anom, now_done) or review_id
        if profit_pct < self.policy.high_profit_threshold_pct:
            return False, review_id
        for ls in leg_statuses:
            cat = ls.get("confirmed_at")
            cat_age = (
                round(now_done - cat, 3)
                if isinstance(cat, (int, float)) and not isinstance(cat, bool) and math.isfinite(cat)
                else None
            )
            publishable, _why = self.policy.check_publish_freshness(
                cat_age, trusted_confirmation=cat_age is not None, profit_pct=profit_pct
            )
            if not publishable or (high_roi and (cat is None or cat < started_at)):
                return True, review_id
        return False, review_id

    def _run_job(self, opp_rec: dict[str, Any], sb, started_at: float, force: bool,
                 generation: int | None = None, rec: RevalidationRecord | None = None) -> dict[str, Any]:
        opp_key = str(opp_rec.get("key") or "")
        legs = list(opp_rec.get("legs") or ())
        if generation is None:
            generation = self._generations.get(opp_key, 0)
        if rec is None:
            with self._lock:
                rec = self._records.get(opp_key) or RevalidationRecord(opp_key=opp_key, generation=generation)
        # Pool pickup: queue_wait = dispatched_mono - requested_mono (Inspector side).
        _dispatch_mono = self._monotonic()
        if rec.requested_mono is None:
            rec.requested_mono = _dispatch_mono
        if rec.dispatched_mono is None:
            rec.dispatched_mono = _dispatch_mono
            rec.dispatched_at = self._clock()
        _pool_wait_ms = max(0.0, (rec.dispatched_mono - rec.requested_mono) * 1000.0)
        _seq_t0 = _dispatch_mono
        _leg_timing: dict[tuple, dict[str, Any]] = {}

        def _release_inflight():
            with self._lock:
                left = self._inflight_opps.get(opp_key, 0) - 1
                if left > 0:
                    self._inflight_opps[opp_key] = left
                else:
                    self._inflight_opps.pop(opp_key, None)
                try:
                    self._lock.notify_all()
                except Exception:
                    pass

        try:
            # Presná identita je podmienka dôkazu: chýbajúce natívne ID sa nikdy nepremieňa
            # na fixture-wide refresh (VerifyScope gap #3). Odmietame pred akoukoľvek sieťou.
            missing = [str(l.get("bookmaker") or "?") for l in legs
                       if not (l.get("bookmaker") and l.get("fixture") and l.get("market_id") and l.get("selection_id"))]
            if missing or len(legs) < 2:
                one_leg = bool(legs) and len(legs) < 2 and not missing
                leg_statuses = [{"bookmaker": str(l.get("bookmaker") or ""), "fixture_id": l.get("fixture"),
                                 "market_id": l.get("market_id"), "selection_id": l.get("selection_id"),
                                 "outcome": l.get("outcome"),
                                 "status": "invalid_legs" if one_leg else "missing_native_ids",
                                 "price": l.get("price"),
                                 "quote_age_sec": None, "quote_updated_at": l.get("updated"),
                                 "confirmed_at": None,
                                 "queue_wait_ms": round(_pool_wait_ms, 3),
                                 "collector_roundtrip_ms": None,
                                 "refresh_elapsed_ms": None,
                                 "deduplicated": False,
                                 "total_ms": round(_pool_wait_ms, 3)} for l in legs]
                return self._finish_record(
                    rec, generation, status=STATE_INVALIDATED,
                    reason="invalid_legs:<2" if one_leg
                    else "missing_native_ids:" + ",".join(missing[:3] or ["empty"]),
                    completed_at=self._clock(), force_fresh=bool(force), review_id=None,
                    leg_statuses=leg_statuses, confirmed_profit=None, allocation=None)
            if opp_rec.get("live"):
                return rec.to_dict()

            anom = consistency.evaluate_price_anomalies(sb, now=started_at, policy=self.policy) if sb is not None else self._anom_from_rec(opp_rec)
            review_id = self._enqueue_high_roi_review(opp_rec, anom, started_at)
            global_force = bool(force or anom.requires_recheck or rec.occurrences)
            reasons = tuple(anom.reasons)
            if rec.occurrences:
                reasons = tuple(dict.fromkeys((*reasons, *opp_rec["anomalies"]["reasons"])))
            profit_pct = float(opp_rec.get("profit") or 0.0)
            age_limit = self.policy.publish_age_limit(profit_pct)
            fresh_window = min(float(self.policy.publish_fresh_without_reval_sec), age_limit)

            # 1. Ktoré nohy povinne potrebujú refresh (baseline #2): Niké varovania aj vek
            # 15–30 s musia ísť s force_fresh — inak koordinátor legálne vráti fresh_enough bez siete.
            mandatory: dict[tuple, bool] = {}
            to_refresh: list[dict[str, Any]] = []
            with self._hub_snapshot(started_at):
                for leg in legs:
                    needs = global_force or self._needs_leg_revalidation(
                        leg, started_at, rec.episode_since)
                    mandatory[(str(leg.get("bookmaker") or ""), str(leg.get("source") or ""),
                               str(leg.get("fixture") or ""), leg.get("market_id"), leg.get("selection_id"))] = bool(needs)
                    if needs:
                        to_refresh.append(leg)

            refresh_reason = ("high_profit_recheck" if profit_pct >= self.policy.high_profit_threshold_pct
                              else "surebet_verify")
            refresh_results = {}
            parallel_collector_ms: float | None = None

            def _refresh_group(group_legs: list[dict[str, Any]],
                               start_mono: float | None = None) -> tuple[dict, dict, float]:
                local_results: dict[tuple, Any] = {}
                local_timing: dict[tuple, dict[str, Any]] = {}
                grp_t0 = self._monotonic() if start_mono is None else start_mono
                grp_collector = 0.0
                for leg in group_legs:
                    bk = str(leg.get("bookmaker") or "")
                    src = str(leg.get("source") or "")
                    fid = str(leg.get("fixture") or "")
                    mid = leg.get("market_id")
                    sid = leg.get("selection_id")
                    lkey = (bk, src, fid, mid, sid)
                    req = refresh_mod.RefreshRequest(
                        bookmaker=bk,
                        fixture_id=fid,
                        candidate_id=opp_key,
                        market_ids=(str(mid),),
                        selection_ids=(str(sid),),
                        reason=refresh_reason,
                        deadline_ms=int(self.deadline_sec * 1000),
                        max_confirmed_age_sec=fresh_window if mandatory[lkey] else age_limit,
                        force_fresh=True,
                        anomaly_reasons=reasons,
                    )
                    _rres, _rt_ms, _wait_ms = self._call_leg_refresh_timed(
                        bk, src, req, started_at=started_at, record=rec)
                    _pre_wait = max(0.0, (grp_t0 - _dispatch_mono) * 1000.0)
                    local_timing[lkey] = {
                        "queue_wait_ms": round(_pool_wait_ms + _pre_wait + _wait_ms, 3),
                        "collector_roundtrip_ms": round(_rt_ms, 3) if _rt_ms is not None else None,
                        "refresh_elapsed_ms": int(getattr(_rres, "elapsed_ms", 0) or 0),
                        "deduplicated": bool(getattr(_rres, "deduplicated", False)),
                        "total_ms": round(_pool_wait_ms + _pre_wait + _wait_ms + (_rt_ms or 0.0), 3),
                    }
                    if _rt_ms is not None:
                        grp_collector += float(_rt_ms)
                    grp_t0 = self._monotonic()
                    local_results[lkey] = _rres
                return local_results, local_timing, grp_collector

            book_groups: dict[str, list[dict[str, Any]]] = {}
            for leg in to_refresh:
                book_groups.setdefault(str(leg.get("bookmaker") or ""), []).append(leg)

            if self._parallel_legs and self._leg_pool is not None and len(book_groups) > 1:
                groups_list = list(book_groups.values())
                submitted_futs = []
                inline_groups = [groups_list[0]]
                for grp in groups_list[1:]:
                    try:
                        submitted_futs.append(self._leg_pool.submit(_refresh_group, grp))
                    except RuntimeError:
                        # Pool už mohol byť zatvorený pri shutdown -> bezpečný inline fallback
                        inline_groups.append(grp)
                group_outputs = []
                first_exc: BaseException | None = None
                for grp in inline_groups:
                    try:
                        group_outputs.append(_refresh_group(grp, _seq_t0))
                        _seq_t0 = self._monotonic()
                    except BaseException as exc:  # noqa: BLE001
                        if first_exc is None:
                            first_exc = exc
                for fut in submitted_futs:
                    try:
                        group_outputs.append(fut.result())
                    except BaseException as exc:  # noqa: BLE001
                        if first_exc is None:
                            first_exc = exc
                if first_exc is not None:
                    raise first_exc
                branch_collectors: list[float] = []
                for lres, ltim, gcol in group_outputs:
                    refresh_results.update(lres)
                    _leg_timing.update(ltim)
                    branch_collectors.append(gcol)
                parallel_collector_ms = max(branch_collectors, default=0.0)
            elif to_refresh:
                lres, ltim, _gcol = _refresh_group(to_refresh, _seq_t0)
                refresh_results.update(lres)
                _leg_timing.update(ltim)

            # 3. Dôkaz z konzumentného store (Hub), nie z ACK: presný zápas/trh/výber,
            # OPEN, cena > 1, dôveryhodné confirmed_at v publish okne; pri povinnej nohe
            # navyše confirmed_at >= started_at (novšie pozorovanie než požiadavka).
            now_done = self._clock()
            clock_ahead = float(getattr(self.policy, "clock_ahead_sec", contract.CLOCK_AHEAD_SEC))
            refreshed_prices: list[float] = []
            failure_reason: str | None = None
            leg_statuses: list[dict[str, Any]] = []

            with self._hub_snapshot(now_done):
                for leg in legs:
                    bk = str(leg.get("bookmaker") or "")
                    src = str(leg.get("source") or "")
                    fid = str(leg.get("fixture") or "")
                    mid = leg.get("market_id")
                    sid = leg.get("selection_id")
                    key = (bk, src, fid, mid, sid)
                    rres = refresh_results.get(key)
                    base = {"bookmaker": bk, "source": src, "fixture_id": fid, "market_id": mid,
                            "selection_id": sid, "outcome": leg.get("outcome"),
                            "quote_updated_at": leg.get("updated"), "detected_updated": leg.get("updated")}
                    _tm = _leg_timing.get(key)
                    if _tm is None:
                        _tm = {"queue_wait_ms": round(_pool_wait_ms, 3), "collector_roundtrip_ms": None,
                               "refresh_elapsed_ms": None, "deduplicated": False,
                               "total_ms": round(max(0.0, (self._monotonic() - rec.requested_mono) * 1000.0), 3)
                               if rec.requested_mono is not None else round(_pool_wait_ms, 3)}
                    base = {**base, **_tm}
                    if rres is not None and not rres.ok:
                        # Timeout/chyba nesmie prepísať predchádzajúcu pečiatku dôkazu.
                        # Plná natívna identita (#5), nie iba selection_id (kolízie naprieč bookmakerami).
                        prev_leg = next((pl for pl in (rec.legs or ())
                                         if pl.get("bookmaker") == bk and pl.get("source") == src and pl.get("fixture_id") == fid
                                         and pl.get("market_id") == mid and pl.get("selection_id") == sid), None)
                        if prev_leg and prev_leg.get("quote_updated_at") is not None:
                            base["confirmed_at"] = prev_leg.get("confirmed_at")
                            base["quote_updated_at"] = prev_leg.get("quote_updated_at")
                        stamp = base["quote_updated_at"]
                        base["quote_age_sec"] = (max(0.0, round(now_done - stamp, 3))
                                                 if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                                                 and math.isfinite(stamp) and 0 < stamp <= now_done + clock_ahead else None)
                        failure_reason = failure_reason or f"{bk}:{rres.status}"
                        leg_statuses.append({**base, "status": rres.status, "error": rres.error,
                                             "price": leg.get("price")})
                        continue
                    if rres is not None and rres.status == refresh_mod.STATUS_REFRESHED:
                        if mid and not getattr(rres, "matched_requested_markets", False):
                            failure_reason = failure_reason or f"{bk}:refresh_market_mismatch"
                            leg_statuses.append({**base, "status": "refresh_market_mismatch", "price": leg.get("price"),
                                                 "quote_age_sec": None, "confirmed_at": None})
                            continue
                        if sid and not getattr(rres, "matched_requested_selections", False):
                            failure_reason = failure_reason or f"{bk}:refresh_selection_mismatch"
                            leg_statuses.append({**base, "status": "refresh_selection_mismatch", "price": leg.get("price"),
                                                 "quote_age_sec": None, "confirmed_at": None})
                            continue

                    cur = self.hub.current_fixture(bk, src, fid, now_done, market_id=mid) if src else None
                    fx = cur[0] if cur else None
                    m = next((x for x in fx.markets if x.id == mid), None) if (fx and mid) else None
                    s = next((x for x in m.selections if x.id == sid), None) if (m and sid) else None
                    if fx is None or m is None or s is None:
                        # Klasifikácia (#7): fixture existuje, chýba trh/výber = odstránené.
                        # Fixture chýba: silent keď zdroj NIE je usable (ttl pretečie),
                        # fixture_removed keď zdravý autoritatívny zdroj zápas skutočne nemá.
                        if fx is not None:
                            st_status = "selection_removed"
                        else:
                            st = self.hub.source_state(bk, src, now_done) if hasattr(self.hub, "source_state") else None
                            usable = bool(st and st.get("usable"))
                            st_status = "fixture_removed" if usable else "source_silent"
                        failure_reason = failure_reason or f"{bk}:{st_status}"
                        leg_statuses.append({**base, "status": st_status, "price": None,
                                             "quote_age_sec": None, "confirmed_at": None})
                        continue
                    if m.status != contract.OPEN or s.status != contract.OPEN or not contract.valid_price(s.price):
                        failure_reason = failure_reason or f"{bk}:market_suspended"
                        leg_statuses.append({**base, "status": "market_suspended", "price": s.price,
                                             "quote_age_sec": None, "confirmed_at": None})
                        continue
                    cat, _prov = contract.market_confirmed_at(fx, m, strict=True)
                    # Skutočný čas citácie: po refreshe autoritatívne pozorovanie zo store
                    # (`m.observed_at`/`confirmed_at` aktuálneho trhu); kandidátny `leg.updated`
                    # (Quote.updated z detekcie) je fallback len keď store čas chýba/je starší
                    # než refresh začiatok a noha nebola povinne refreshovaná.
                    market_obs = m.observed_at if isinstance(m.observed_at, (int, float)) and m.observed_at > 0 else None
                    store_at = cat if cat is not None else market_obs
                    leg_upd = leg.get("updated")
                    if not (isinstance(leg_upd, (int, float)) and not isinstance(leg_upd, bool)
                            and math.isfinite(leg_upd) and leg_upd > 0 and leg_upd <= now_done + clock_ahead):
                        leg_upd = None
                    if store_at is not None and (mandatory.get(key, False) or leg_upd is None or store_at >= leg_upd):
                        quote_updated = store_at
                    else:
                        quote_updated = leg_upd
                    if isinstance(quote_updated, (int, float)) and not isinstance(quote_updated, bool) and math.isfinite(quote_updated):
                        raw_age = round(now_done - quote_updated, 3)
                        quote_age = None if raw_age < -clock_ahead else max(0.0, raw_age)
                    else:
                        quote_age = None
                    cat_age = (
                        round(now_done - cat, 3)
                        if isinstance(cat, (int, float)) and not isinstance(cat, bool) and math.isfinite(cat)
                        else None
                    )
                    publishable, _why = self.policy.check_publish_freshness(
                        cat_age, trusted_confirmation=cat_age is not None, profit_pct=profit_pct)
                    stale = (not publishable) or (mandatory.get(key, False) and (cat is None or cat < started_at))
                    if stale:
                        failure_reason = failure_reason or f"{bk}:stale_after_refresh"
                        leg_statuses.append({**base, "quote_updated_at": quote_updated, "status": "stale_after_refresh", "price": float(s.price),
                                             "confirmed_at": cat, "quote_age_sec": quote_age})
                        continue
                    refreshed_prices.append(float(s.price))
                    stamp = _selection_confirmed_at(s, m, leg, rres, started_at, now_done, cat, quote_updated)
                    # A later confirmation may carry a longer max_age. It must not extend this proof.
                    valid_until = min(v for v in (cur[1], fx.start, cat + (m.max_age or fx.max_age)) if v is not None)
                    leg_statuses.append({**base, "quote_updated_at": quote_updated, "native_valid_until": valid_until,
                                         "selection_confirmed_at": stamp, "native_role": s.role, "continuity": cur[2],
                                         "pilot_confirmed_at": stamp if len(legs) == 2 else None,
                                         "status": rres.status if rres is not None else refresh_mod.STATUS_FRESH_ENOUGH,
                                         "price": float(s.price), "confirmed_at": cat, "quote_age_sec": quote_age})

            confirmed_profit: float | None = None
            estimated_profit: float | None = None
            allocation: dict[str, Any] | None = None
            estimate_only = False
            if failure_reason is None and len(refreshed_prices) == len(legs) and len(refreshed_prices) >= 2:
                allocation = self._publish_allocation(leg_statuses, opp_rec.get("budget", opp_rec.get("stake")), opp_rec=opp_rec)
                if allocation is not None:
                    confirmed_profit = round(float(allocation.get("profit_pct")), 3)
                else:
                    inv = sum(1.0 / p for p in refreshed_prices)
                    confirmed_profit = round(((1.0 / inv) - 1.0) * 100.0, 3) if inv > 0 else -100.0
                if confirmed_profit < self.min_profit_pct \
                        or (allocation is not None and allocation.get("meets_min_profit") is not True):
                    failure_reason = f"profit_dropped:{confirmed_profit:.2f}%"
                    allocation = None
                elif allocation is not None and allocation.get("guarantee_safe") is not True:
                    if self._is_estimate_only_denial(allocation, opp_rec):
                        estimate_only = True
                        estimated_profit = confirmed_profit
                        confirmed_profit = None
                        allocation["preliminary"] = True
                    else:
                        failure_reason = f"{legs[0].get('bookmaker') or ''}:allocation_not_guaranteed"
                        allocation = None
                elif allocation is None:
                    failure_reason = f"{legs[0].get('bookmaker') or ''}:allocation_invalid"
                else:
                    # Post-reprice escalation (#3): review enqueue AND the stricter
                    # freshness gate are independent — >=20 % must not skip the
                    # high-profit age check via elif chaining. Same gate as estimate.
                    _stale, review_id = self._repriced_roi_gate(
                        confirmed_profit, leg_statuses, opp_rec, started_at, now_done, review_id)
                    if _stale:
                        failure_reason = f"{legs[0].get('bookmaker') or ''}:stale_after_refresh"
                        allocation = None
            if failure_reason is None and estimate_only and allocation is not None and estimated_profit is not None:
                # Rovnaká repriced brána ako pri garancii (provisional estimate aj
                # unverified settlement): >=10 % okno 15 s, >=20 % review + post-request.
                _stale, review_id = self._repriced_roi_gate(
                    estimated_profit, leg_statuses, opp_rec, started_at, now_done, review_id)
                if _stale:
                    failure_reason = f"{legs[0].get('bookmaker') or ''}:stale_after_refresh"
                    allocation = None
            if failure_reason is None and estimate_only and allocation is not None:
                return self._finish_record(
                    rec, generation, status=STATE_ESTIMATED,
                    reason="fresh_estimate_not_guaranteed",
                    completed_at=now_done, force_fresh=global_force, review_id=review_id,
                    leg_statuses=leg_statuses, confirmed_profit=None, allocation=allocation,
                    estimated_profit=estimated_profit, quotes_fresh=True, guarantee_verified=False,
                    collector_roundtrip_ms=parallel_collector_ms)
            if failure_reason is None:
                return self._finish_record(
                    rec, generation, status=STATE_CONFIRMED,
                    reason="refreshed" if to_refresh else "fresh_enough",
                    completed_at=now_done, force_fresh=global_force, review_id=review_id,
                    leg_statuses=leg_statuses, confirmed_profit=confirmed_profit, allocation=allocation,
                    estimated_profit=confirmed_profit, quotes_fresh=True, guarantee_verified=True,
                    fresh_enough=not to_refresh,
                    collector_roundtrip_ms=parallel_collector_ms)
            return self._finish_record(
                rec, generation, status=STATE_INVALIDATED, reason=failure_reason,
                completed_at=now_done, force_fresh=global_force, review_id=review_id,
                leg_statuses=leg_statuses, confirmed_profit=confirmed_profit,
                estimated_profit=estimated_profit, allocation=None,
                collector_roundtrip_ms=parallel_collector_ms)
        except Exception as e:
            log.debug("revalidácia príležitosti %s zlyhala", opp_key, exc_info=True)
            try:
                return self._finish_record(
                    rec, generation, status=STATE_INVALIDATED, reason=f"error:{type(e).__name__}",
                    completed_at=self._clock(), force_fresh=bool(force), review_id=None,
                    leg_statuses=[], confirmed_profit=None, allocation=None)
            except Exception:
                return rec.to_dict()
        finally:
            _release_inflight()

    def _anom_from_rec(self, opp_rec: dict[str, Any]) -> consistency.PriceAnomalyReport:
        profit = float(opp_rec.get("profit") or 0.0)
        reasons: list[str] = []
        requires_recheck = False
        requires_review = False
        if self.policy.requires_high_roi_review(profit):
            reasons.append("high_roi_review")
            requires_recheck = True
            requires_review = True
        elif profit >= self.policy.high_profit_threshold_pct:
            reasons.append("high_profit_recheck")
            requires_recheck = True
        return consistency.PriceAnomalyReport(
            requires_recheck=requires_recheck,
            requires_review=requires_review,
            reasons=tuple(reasons),
        )
