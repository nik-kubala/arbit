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

from .. import config
from ..arbitrage import classify_opportunities
from ..matcher import current_cohort, resolve_verified
from ..match_store import evidence_snapshot
from ..publication import native_fields, validate
from ..notifier import market_label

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
        counts = {"prematch": 0, "live": 0, "events": {}, "identity_decisions": {}}
        with self.hub.snapshot(now):                          # jeden lokálny okamih pre celý výpočet
            el = self.eligibility()
            family = {bk: fam for fam, members in el["families"].items() for bk in members}   # raz za cyklus
            if el["ok"]:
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
                    resolved = resolve_verified(exports, evidence=evidence)
                    counts["identity_decisions"]["live" if live else "prematch"] = resolved.decisions[:200]
                    ops = classify_opportunities(
                        resolved.confirmed, total_stake=self.params.get("stake") or config.TOTAL_STAKE,
                        min_profit=min_p, max_profit=config.LIVE_MAX_PROFIT if live else config.MAX_PROFIT,
                        max_age_sec=max_age, round_to=config.STAKE_ROUND, family=family.__getitem__, now=now)
                    found += [(sb, live, max_age) for sb in ops.confirmed + ops.provisional]
        checked_at = self._clock()
        final = evidence_snapshot(now=checked_at)             # I/O registra: pred zámkom aj pred kontrolami
        with self._lock, self.hub.snapshot(checked_at):        # bodové kontroly nad jedným okamihom
            current = set()
            self._active = {}
            for sb, live, max_age in found:
                if self._block_reason(sb, final, checked_at, max_age, family) is not None:
                    continue
                counts["live" if live else "prematch"] += 1
                rec = self._record(sb, live, max_age, now, family)
                old = self.opps.get(rec["key"])
                if old is not None:
                    rec["first_seen"] = old["first_seen"]
                    rec["best_profit"] = max(old.get("best_profit", 0), rec["profit"])
                    rec["changes"] = old.get("changes", 0) + (old["profit"] != rec["profit"])
                self.opps[rec["key"]] = rec
                current.add(rec["key"])
                self._active[rec["key"]] = (sb, max_age)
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
            self.last_run, self.runs, self.error, self.last_counts = now, self.runs + 1, None, counts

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

    def _record(self, sb, live: bool, max_age, now: float, family: dict[str, str]) -> dict:
        legs = []
        for leg in sb.legs:
            fields = native_fields(leg)
            src, mid, sid, fid = (fields.get(k) for k in ("source", "market_id", "selection_id", "fixture"))
            tr = self.hub.track((leg.bookmaker, src, fid)) if src else None
            m = next((x for x in tr.fx.markets if x.id == mid), None) if tr else None
            s = next((x for x in m.selections if x.id == sid), None) if m else None
            legs.append({"outcome": leg.outcome, "bookmaker": leg.bookmaker, "family": family.get(leg.bookmaker),
                         "price": leg.price, "stake": leg.stake, "link": leg.link, "updated": leg.updated,
                         **fields,
                         "event_name": tr.fx.name if tr else None, "market_name": m.name if m else None,
                         "selection_name": s.name if s else None, "type_id": m.type_id if m else None,
                         "semantics": asdict(m.semantics) if m is not None and m.semantics else None})
        ev = sb.event
        sems = [l["semantics"] for l in legs if l["semantics"]]
        return {"key": sb.key, "live": live, "market": sb.market, "label": market_label(sb.market),
                "identity_verified": sb.identity_verified, "settlement": sb.settlement, "klass": sb.klass,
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
        now = self._clock()
        evidence = evidence_snapshot(now=now)                 # I/O registra: nikdy pod zámkom
        with self._lock, self.hub.snapshot(now):              # bodové kontroly nad jedným okamihom
            for key, (sb, max_age) in list(self._active.items()):
                family = {l["bookmaker"]: l["family"] for l in self.opps[key]["legs"]}
                why = self._block_reason(sb, evidence, now, max_age, family)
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
