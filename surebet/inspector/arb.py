"""Ručne spúšťané vyhľadávanie arbitráží nad dátami inšpektora.

Používa zjednotený export, overenú identitu a tú istú publikačnú bránu ako scanner.
Rodiny stávkoviek dodáva len `hub.family` (register,
--family, súbor producentov); stávkovka bez jednoznačnej rodiny sa nezúčastní. Nič neodosiela, nestavia
tikety a neovplyvňuje produkčný scanner – beží len v procese inšpektora, kým ho používateľ nezastaví.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict
from itertools import combinations

from .. import config
from ..arbitrage import classify_opportunities
from ..incremental_match import MatchMemo
from ..matcher import current_cohort, resolve_verified
from ..match_store import evidence_snapshot
from ..models import ProvisionalGroup
from ..publication import native_fields, validate
from ..notifier import market_label
from . import confidence

log = logging.getLogger("surebet.inspector")
SCAN_SEC = 2.0
KEEP_INVALID_SEC = 600.0
KEEP_INVALID_MAX = 200


class ArbSearch:
    def __init__(self, hub, clock=time.time, interval: float = SCAN_SEC):
        self.hub, self._clock, self.interval = hub, clock, interval
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.running = False
        self.params: dict = {}
        self.opps: dict[str, dict] = {}
        self._active: dict = {}
        self._candidates = confidence.CandidateMemo()
        self._match = {False: MatchMemo(), True: MatchMemo()}
        self._diagnostic_stamps: dict = {}
        self.started_at = self.stopped_at = self.last_run = None
        self.runs = 0
        self.error: str | None = None
        self.last_counts: dict = {}

    # ------------------------------------------------------------------ ovládanie

    def eligibility(self) -> dict:
        fams, excluded = self.hub.arb_books()
        ok = len(fams) >= 2
        reason = None if ok else (
            "žiadna stávkovka so známou rodinou nemá dostupný zdroj" if not fams else
            f"použiteľná je len rodina {next(iter(fams))} – arbitráž potrebuje aspoň dve nezávislé stávkovky")
        if not ok and excluded:
            reason += "; bez overenej rodiny (vyradené): " + ", ".join(e["bookmaker"] for e in excluded)
        return {"ok": ok, "families": fams, "excluded": excluded, "reason": reason}

    def start(self, min_profit: float | None = None, stake: float | None = None) -> tuple[bool, str]:
        el = self.eligibility()
        if not el["ok"]:
            return False, el["reason"]
        with self._lock:
            self.params = {"min_profit": min_profit, "stake": stake or config.TOTAL_STAKE}
            self.running, self.started_at, self.stopped_at, self.error = True, self._clock(), None, None
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True, name="inspector-arb")
                self._thread.start()
        self._wake.set()
        return True, "spustené"

    def stop(self) -> None:
        with self._lock:
            if self.running:
                self.running, self.stopped_at = False, self._clock()
        self._wake.set()

    def _loop(self) -> None:
        while True:
            with self._lock:
                if not self.running:
                    self._thread = None
                    return
            try:
                self.run_once()
            except Exception as e:  # noqa: BLE001 – chyba výpočtu nesmie zhodiť inšpektor; je vidno v UI
                log.exception("arbitráž inšpektora zlyhala")
                self.error = f"{type(e).__name__}: {e}"
                with self._lock:
                    self._active.clear()
                    for opp in self.opps.values():
                        if opp["state"] == "active":
                            opp.update(state="invalid", invalid_at=self._clock(), reason="chyba výpočtu",
                                       identity_verified=False)
            self._wake.wait(self.interval)
            self._wake.clear()

    # ------------------------------------------------------------------ výpočet

    def run_once(self) -> None:
        now = self._clock()
        evidence = evidence_snapshot(now=now)                 # I/O registra: nikdy pod zámkom
        found: list = []
        counts = {"prematch": 0, "live": 0, "events": {}, "identity_decisions": {}, "diagnostic": {}}
        observed = {}
        with self.hub.snapshot(now) as snapshot:              # jeden lokálny okamih pre celý výpočet
            el = self.eligibility()
            family = {bk: fam for fam, members in el["families"].items() for bk in members}   # raz za cyklus
            if el["ok"]:
                witnesses = confidence.witness_snapshot(snapshot, family) if evidence.available else {}
                for live in (False, True):
                    sports = frozenset(config.LIVE_SPORTS) if live and config.LIVE_SPORTS else None
                    exports, families = [], set()
                    for bk in family:
                        events, _report = self.hub.export(bk, live, now, sports)
                        counts["events"][f"{bk}/{'live' if live else 'prematch'}"] = len(events)
                        if events:
                            exports.append(events)
                            families.add(family[bk])
                    if len(families) < 2:
                        continue
                    min_p = self.params.get("min_profit")
                    if min_p is None:
                        min_p = config.LIVE_MIN_PROFIT if live else config.MIN_PROFIT
                    max_age = (config.LIVE_MAX_AGE_SEC if live else config.MAX_ODDS_AGE_MIN * 60) or None
                    resolved = resolve_verified(exports, evidence=evidence, memo=self._match[live])
                    phase = "live" if live else "prematch"
                    counts["identity_decisions"][phase] = resolved.decisions[:200]
                    options = dict(total_stake=self.params.get("stake") or config.TOTAL_STAKE, min_profit=min_p,
                                   max_profit=config.LIVE_MAX_PROFIT if live else config.MAX_PROFIT,
                                   max_age_sec=max_age, round_to=config.STAKE_ROUND, family=family.__getitem__, now=now)
                    ops = classify_opportunities(resolved.confirmed, **options)
                    found += [(sb, live, max_age, None) for sb in ops.confirmed + ops.provisional]
                    rows = witnesses.get(live, ())
                    observed[live] = confidence.stamp(rows)
                    plan = self._candidates.get(live, exports, evidence, resolved, family, now, rows, observed[live])
                    diag = counts["diagnostic"][phase] = dict(plan.counts, opportunities=0, candidates=0,
                                                              stamp_changed=0, native_invalid=0)
                    if plan.groups:
                        before = len(found)
                        found.extend((sb, live, max_age, diagnostic)
                                     for sb, diagnostic in self._diagnostic_opps(exports, resolved, plan, options))
                        diag["candidates"] = len(found) - before   # matematicky ziskové nad min. maržou
        checked_at = self._clock()
        final = evidence_snapshot(now=checked_at)             # I/O registra: pred zámkom aj pred kontrolami
        with self._lock, self.hub.snapshot(checked_at) as snapshot:
            current = set()
            self._active = {}
            self._diagnostic_stamps = self._current_stamps(snapshot, family, found) if evidence.revision == final.revision else {}
            computed = {live: confidence.stamp_index(stamp) for live, stamp in observed.items()
                        if live in self._diagnostic_stamps}
            checked = {}
            for sb, live, max_age, diagnostic in found:
                if diagnostic is None:
                    if self._block_reason(sb, final, checked_at, max_age, family) is not None:
                        continue
                    rating = self._verified_confidence(sb)
                else:
                    rating, native = diagnostic
                    diag = counts["diagnostic"]["live" if live else "prematch"]
                    if live not in self._diagnostic_stamps or not confidence.same_members(
                            computed[live], self._diagnostic_stamps[live], sb.event.members):
                        diag["stamp_changed"] += 1          # hlavičky členov sa zmenili počas výpočtu
                        continue
                    if not confidence.native_valid(sb, native, checked_at, max_age, self.hub.current_fixture, checked):
                        diag["native_invalid"] += 1         # natívna cena/autorita už nesedí
                        continue
                    diag["opportunities"] += 1
                counts["live" if live else "prematch"] += 1
                rec = self._record(sb, live, max_age, now, family, rating, diagnostic is not None)
                old = self.opps.get(rec["key"])
                if old is not None:
                    rec["first_seen"] = old["first_seen"]
                    rec["best_profit"] = max(old.get("best_profit", 0), rec["profit"])
                    rec["changes"] = old.get("changes", 0) + (old["profit"] != rec["profit"])
                self.opps[rec["key"]] = rec
                current.add(rec["key"])
                self._active[rec["key"]] = (sb, max_age, None if diagnostic is None else native)
            for key, opp in self.opps.items():
                if key not in current and opp["state"] == "active":
                    opp.update(state="invalid", invalid_at=now,
                               identity_verified=False,
                               reason=el["reason"] if not el["ok"] else self._why(opp, now))
            for key in [k for k, o in self.opps.items()
                        if o["state"] == "invalid" and now - o["invalid_at"] > KEEP_INVALID_SEC]:
                del self.opps[key]
            gone = sorted((o for o in self.opps.values() if o["state"] == "invalid"), key=lambda o: o["invalid_at"])
            for o in gone[:max(0, len(gone) - KEEP_INVALID_MAX)]:
                del self.opps[o["key"]]
            self._diagnostic_revision = final.revision
            self._diagnostic_family = family
            self.last_run, self.runs, self.error, self.last_counts = now, self.runs + 1, None, counts

    @staticmethod
    def _current_stamps(snapshot, family, found):
        phases = {live for _, live, _, diagnostic in found if diagnostic is not None}
        if not phases:
            return {}
        rows = confidence.witness_snapshot(snapshot, family)
        return {live: confidence.stamp_index(confidence.stamp(rows[live])) for live in phases}

    @staticmethod
    def _diagnostic_opps(exports, resolved, plan, options):
        native = {event.id: event for events in exports for event in events}
        proven = {mid: frozenset(ev.members) for ev in resolved.confirmed if ev.identity_proof for mid in ev.members}
        pairs_by_event = {}
        groups = []
        for members, pairs in plan.groups:
            if sum(bool(native[mid].markets) for mid in members) < 2:
                continue
            ev = confidence.merge(members, pairs, native)
            groups.append(ProvisionalGroup(ev, ["identity_unverified"], list(members)))
            pairs_by_event[ev.id] = pairs
        if not groups:
            return
        for sb in classify_opportunities([], groups, **options).provisional:
            if not all(leg.quote is not None and leg.quote.ref for leg in sb.legs):
                continue
            selected = {f"{leg.bookmaker}:{leg.quote.ref}" for leg in sb.legs}
            if selected <= proven.get(min(selected), frozenset()):
                continue                        # overiteľný podsúbor patrí len overenej ceste
            rating = confidence.for_legs(pairs_by_event[sb.event.id], selected)
            if rating is not None:
                score, pairs = rating
                yield sb, ({"score": score, "pairs": [asdict(p) for p in pairs]}, native)

    @staticmethod
    def _verified_confidence(sb):
        proof = sb.event.identity_proof
        selected = sorted({f"{leg.bookmaker}:{leg.quote.ref}" for leg in sb.legs})
        support = ["Presný výkop a overené poradie oboch účastníkov", "Overená jedinečnosť inštancie"]
        if any(kind == "competition" for kind, _ in proof.contexts):
            support.append("Overené identity oboch účastníkov a spoločnej súťaže")
        if any(kind != "competition" for kind, _ in proof.contexts):
            support.append("Spoločná overená externá referencia")
        return {"score": 100, "pairs": [asdict(confidence.Pair(
            a, b, 100, "same" if sb.event.orient[a] == sb.event.orient[b] else "swapped",
            100, 100, 0, tuple(support), ())) for a, b in combinations(selected, 2)]}

    def _block_reason(self, sb, evidence, now, max_age, family):
        if any(self.hub.family(leg.bookmaker)["family"] != family.get(leg.bookmaker) for leg in sb.legs):
            return "rodina stávkovky sa zmenila"
        why = validate(sb, evidence, now, max_age, current=self.hub.current_fixture)
        if why is not None:
            return why
        if not current_cohort(sb.event, evidence, now, self.hub.identity_candidates):
            sb.identity_verified, sb.identity_valid_until = False, None
            return "konkurenčný zápas alebo rozporná identita"
        return None

    def _record(self, sb, live: bool, max_age, now: float, family: dict[str, str], rating, diagnostic: bool) -> dict:
        legs = []
        for leg in sb.legs:
            fields = native_fields(leg)
            src, mid, sid, fid = (fields.get(k) for k in ("source", "market_id", "selection_id", "fixture"))
            current = self.hub.current_fixture(leg.bookmaker, src, fid, now, market_id=mid) if src else None
            fx = current[0] if current else None
            m = next((x for x in fx.markets if x.id == mid), None) if fx else None
            s = next((x for x in m.selections if x.id == sid), None) if m else None
            legs.append({"outcome": leg.outcome, "bookmaker": leg.bookmaker, "family": family.get(leg.bookmaker),
                         "price": leg.price, "stake": leg.stake, "link": leg.link, "updated": leg.updated,
                         "event_link": fx.url if fx else None,
                         **fields,
                         "event_name": fx.name if fx else None, "market_name": m.name if m else None,
                         "selection_name": s.name if s else None, "type_id": m.type_id if m else None,
                         "semantics": asdict(m.semantics) if m is not None and m.semantics else None})
        ev = sb.event
        sems = [l["semantics"] for l in legs if l["semantics"]]
        return {"key": sb.key, "live": live, "market": sb.market, "label": market_label(sb.market),
                "identity_verified": sb.identity_verified, "settlement": sb.settlement, "klass": sb.klass,
                "identity_provisional": diagnostic, "match_confidence": rating,
                "identity_valid_until": sb.identity_valid_until,
                "profit": round(sb.profit_pct, 3), "best_profit": round(sb.profit_pct, 3), "stake": sb.total_stake,
                "event": {"id": ev.id, "sport": ev.sport, "league": ev.league, "home": ev.home, "away": ev.away,
                          "start": ev.start.timestamp(), "live": ev.live, "score": ev.score, "clock": ev.clock},
                "legs": legs, "max_age": max_age, "first_seen": now, "last_seen": now, "state": "active",
                "reason": None, "invalid_at": None, "changes": 0,
                # rovnaký kľúč scannera = rovnaký význam podľa semantics.engine_market; nohy krížových trhov
                # (1X2 vs. dvojitá šanca) majú zámerne rôzne rodiny, preto sa porovnáva obdobie a rozsah
                "equivalence": {"engine_key": sb.market,
                                "period_scope": sorted({f"{x['period']}/{x['scope']}" for x in sems}),
                                "verified": len(sems) == len(legs)}}

    def _why(self, opp: dict, now: float) -> str:
        """Prečo predtým platná príležitosť zmizla – podľa aktuálneho stavu nôh v store a trackeri."""
        for leg in opp["legs"]:
            who = f"{leg['bookmaker']}"
            v = next((s for s in self.hub.streams(leg["bookmaker"], now) if s.id == leg["source"]), None)
            if v is None or not v.available:
                return f"{who}: zdroj {leg['source']} nedostupný ({'; '.join(v.why) if v else 'neznámy'})"
            if self.hub.family(leg["bookmaker"])["family"] != leg["family"]:
                return f"{who}: rodina stávkovky už nie je overená"
            tr = self.hub.track((leg["bookmaker"], leg["source"], leg["fixture"]))
            if tr is None or tr.removed_at is not None:
                return f"{who}: zápas zmizol z ponuky"
            fx = tr.fx
            if fx.live != opp["live"]:
                return f"{who}: zápas prešiel do LIVE"
            m = next((x for x in fx.markets if x.id == leg["market_id"]), None)
            if m is None:
                return f"{who}: trh odstránený"
            if m.status != "open":
                return f"{who}: trh {'pozastavený' if m.status == 'suspended' else m.status}"
            s = next((x for x in m.selections if x.id == leg["selection_id"]), None)
            if s is None:
                return f"{who}: výber odstránený"
            if s.status != "open" or not s.offered:
                return f"{who}: výber nie je v ponuke ({s.status})"
            if s.price != leg["price"]:
                return f"{who}: kurz sa zmenil {leg['price']} → {s.price}"
            confirmed = m.confirmed_at or fx.confirmed_at
            if now > confirmed + (m.max_age or fx.max_age):
                return f"{who}: kurz expiroval (potvrdený pred {now - confirmed:.0f} s)"
            if opp["max_age"] and now - confirmed > opp["max_age"]:
                return f"{who}: kurz starší než limit {opp['max_age']:.0f} s"
        return "kombinácia už nespĺňa podmienky (marža pod minimom alebo zmena párovania)"

    def state(self) -> dict:
        while True:
            with self._lock:
                generation = self.runs
            now = self._clock()
            evidence = evidence_snapshot(now=now)             # I/O registra: nikdy pod zámkom
            with self._lock:
                if generation == self.runs:
                    return self._state(now, evidence)

    def _state(self, now, evidence) -> dict:
        with self.hub.snapshot(now) as snapshot:
            checked = {}
            current_family = {bk: fam for fam, members in self.eligibility()["families"].items() for bk in members}
            stamps = self._current_stamps(snapshot, current_family, (
                (sb, sb.event.live, max_age, native) for sb, max_age, native in self._active.values()
            )) if self._active and current_family == self._diagnostic_family and evidence.revision == self._diagnostic_revision else {}
            for key, (sb, max_age, native) in list(self._active.items()):
                family = {l["bookmaker"]: l["family"] for l in self.opps[key]["legs"]}
                if native is None:
                    why = self._block_reason(sb, evidence, now, max_age, family)
                elif (now < self.last_run or sb.event.live not in stamps or not confidence.same_members(
                        self._diagnostic_stamps.get(sb.event.live, {}), stamps[sb.event.live], sb.event.members)):
                    why = "zmenili sa dôkazy alebo konkurenti párovania"
                elif ((not sb.event.live and any(native[mid].start.timestamp() <= now for mid in sb.event.members))
                      or not confidence.native_valid(sb, native, now, max_age, self.hub.current_fixture, checked)):
                    why = "natívna noha už nie je aktuálna"
                else:
                    why = None
                if why is not None:
                    self.opps[key].update(state="invalid", invalid_at=now,
                                          reason=f"{why}: {self._why(self.opps[key], now)}",
                                          identity_verified=False)
                    del self._active[key]
                else:
                    self.opps[key]["identity_valid_until"] = sb.identity_valid_until
            opps = []
            for row in sorted(self.opps.values(), key=lambda o: (o["state"] != "active", -o["profit"])):
                verified = self.running and row["state"] == "active" and row["identity_verified"]
                actionable = verified and row["settlement"] == "verified" and row["klass"] == "confirmed"
                view = dict(row, identity_verified=verified, actionable=actionable)
                if not verified and not row["identity_provisional"]:
                    view["match_confidence"] = {"score": None, "pairs": []}
                if not actionable:
                    view["stake"] = None
                    view["legs"] = [dict(leg, stake=None, link=None) for leg in row["legs"]]
                opps.append(view)
            return {"now": now, "running": self.running, "params": self.params,
                    "started_at": self.started_at, "stopped_at": self.stopped_at, "last_run": self.last_run,
                    "runs": self.runs, "error": self.error, "counts": self.last_counts,
                    "eligibility": self.eligibility(), "opportunities": opps,
                    "config": {"min_profit": config.MIN_PROFIT, "live_min_profit": config.LIVE_MIN_PROFIT,
                               "stake": config.TOTAL_STAKE, "round_to": config.STAKE_ROUND,
                               "max_age_prematch_sec": config.MAX_ODDS_AGE_MIN * 60 or None,
                               "max_age_live_sec": config.LIVE_MAX_AGE_SEC or None,
                               "live_sports": list(config.LIVE_SPORTS)}}
