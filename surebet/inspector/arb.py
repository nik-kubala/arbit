"""Ručne spúšťané vyhľadávanie arbitráží nad dátami inšpektora.

Používa existujúci reťazec scannera nad zjednoteným pohľadom stávkovky (`hub.export` = `resolve` + pravidlá
`bridge`: len overená sémantika, len dostupné prúdy, expirácia kurzov) -> `matcher.merge_sources` ->
`arbitrage.find_surebets` (flipped tímy, vklady). Rodiny stávkoviek dodáva len `hub.family` (register,
--family, súbor producentov); stávkovka bez jednoznačnej rodiny sa nezúčastní. Nič neodosiela, nestavia
tikety a neovplyvňuje produkčný scanner – beží len v procese inšpektora, kým ho používateľ nezastaví.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict

from .. import config
from ..arbitrage import find_surebets, leg_market
from ..matcher import merge_sources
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
            self._wake.wait(self.interval)
            self._wake.clear()

    # ------------------------------------------------------------------ výpočet

    def run_once(self) -> None:
        now = self._clock()
        el = self.eligibility()
        found: list = []
        counts = {"prematch": 0, "live": 0, "events": {}}
        if el["ok"]:
            family = {bk: fam for fam, members in el["families"].items() for bk in members}
            books = list(family)
            for live in (False, True):
                sports = frozenset(config.LIVE_SPORTS) if live and config.LIVE_SPORTS else None
                exports, families = [], set()
                for bk in books:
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
                sbs = find_surebets(merge_sources(exports), self.params.get("stake") or config.TOTAL_STAKE, min_p,
                                    config.LIVE_MAX_PROFIT if live else config.MAX_PROFIT, max_age_sec=max_age,
                                    round_to=config.STAKE_ROUND, family=family.__getitem__)
                counts["live" if live else "prematch"] = len(sbs)
                found += [(sb, live, max_age) for sb in sbs]
        with self._lock:
            current = set()
            for sb, live, max_age in found:
                rec = self._record(sb, live, max_age, now, el["families"])
                old = self.opps.get(rec["key"])
                if old is not None:
                    rec["first_seen"] = old["first_seen"]
                    rec["best_profit"] = max(old.get("best_profit", 0), rec["profit"])
                    rec["changes"] = old.get("changes", 0) + (old["profit"] != rec["profit"])
                self.opps[rec["key"]] = rec
                current.add(rec["key"])
            for key, opp in self.opps.items():
                if key not in current and opp["state"] == "active":
                    opp.update(state="invalid", invalid_at=now,
                               reason=el["reason"] if not el["ok"] else self._why(opp, now))
            for key in [k for k, o in self.opps.items()
                        if o["state"] == "invalid" and now - o["invalid_at"] > KEEP_INVALID_SEC]:
                del self.opps[key]
            gone = sorted((o for o in self.opps.values() if o["state"] == "invalid"), key=lambda o: o["invalid_at"])
            for o in gone[:max(0, len(gone) - KEEP_INVALID_MAX)]:
                del self.opps[o["key"]]
            self.last_run, self.runs, self.error, self.last_counts = now, self.runs + 1, None, counts

    def _record(self, sb, live: bool, max_age, now: float, fams: dict[str, list[str]]) -> dict:
        family = {bk: fam for fam, members in fams.items() for bk in members}
        legs = []
        for leg in sb.legs:
            quotes = sb.event.markets.get(leg_market(sb.market, leg.outcome), {}).get(leg.outcome, [])
            q = next((q for q in quotes if q.bookmaker == leg.bookmaker and q.price == leg.price), None)
            src, mid, sid = (q.trace.split("|", 2) if q is not None and q.trace else (None, None, None))
            fid = q.ref if q is not None else None
            tr = self.hub.track((leg.bookmaker, src, fid)) if src else None
            m = next((x for x in tr.fx.markets if x.id == mid), None) if tr else None
            s = next((x for x in m.selections if x.id == sid), None) if m else None
            legs.append({"outcome": leg.outcome, "bookmaker": leg.bookmaker, "family": family.get(leg.bookmaker),
                         "price": leg.price, "stake": leg.stake, "link": leg.link, "updated": leg.updated,
                         "expires": q.expires if q is not None else None, "source": src, "fixture": fid,
                         "market_id": mid, "selection_id": sid, "trace": q.trace if q is not None else None,
                         "event_name": tr.fx.name if tr else None, "market_name": m.name if m else None,
                         "selection_name": s.name if s else None, "type_id": m.type_id if m else None,
                         "semantics": asdict(m.semantics) if m is not None and m.semantics else None})
        ev = sb.event
        sems = [l["semantics"] for l in legs if l["semantics"]]
        return {"key": sb.key, "live": live, "market": sb.market, "label": market_label(sb.market),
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
        with self._lock:
            opps = sorted(self.opps.values(), key=lambda o: (o["state"] != "active", -o["profit"]))
            return {"now": self._clock(), "running": self.running, "params": self.params,
                    "started_at": self.started_at, "stopped_at": self.stopped_at, "last_run": self.last_run,
                    "runs": self.runs, "error": self.error, "counts": self.last_counts,
                    "eligibility": self.eligibility(), "opportunities": opps,
                    "config": {"min_profit": config.MIN_PROFIT, "live_min_profit": config.LIVE_MIN_PROFIT,
                               "stake": config.TOTAL_STAKE, "round_to": config.STAKE_ROUND,
                               "max_age_prematch_sec": config.MAX_ODDS_AGE_MIN * 60 or None,
                               "max_age_live_sec": config.LIVE_MAX_AGE_SEC or None,
                               "live_sports": list(config.LIVE_SPORTS)}}
