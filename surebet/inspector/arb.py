"""Ručne spúšťané vyhľadávanie arbitráží nad dátami inšpektora, voliteľne s porovnaním dvoch profilov párovania.

Používa zjednotený export, overenú identitu a tú istú publikačnú bránu ako scanner.
Rodiny stávkoviek dodáva len `hub.family` (register,
--family, súbor producentov); stávkovka bez jednoznačnej rodiny sa nezúčastní. Nič neodosiela, nestavia
tikety a neovplyvňuje produkčný scanner – beží len v procese inšpektora, kým ho používateľ nezastaví.

Dráha A počíta s produkčným profilom (surebet/match_profiles.py; ten istý číta scanner), dráha B s tieňovým
profilom, len keď je porovnanie zapnuté. Obe dostanú ten istý nemenný vstup (`Input`: exporty, register, čas) a
tú istú kontrolu po výpočte (`Check`: čas, register a snímka hubu); vlastné majú pamäte párovania, kandidátov,
životné cykly príležitostí a históriu. B beží až po A, len ak to dovolí stráž zdrojov (`compare.ShadowGuard`);
vynechaný vstup je zapísaný ako medzera. B nikdy nič nepublikuje ani nezapisuje do registra identít.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from itertools import combinations

from .. import config, consistency, match_profiles
from ..arbitrage import classify_opportunities
from ..ingestion import deeplink
from ..incremental_match import MatchMemo
from ..matcher import current_cohort, resolve_verified
from ..match_store import evidence_snapshot
from ..models import ProvisionalGroup
from ..publication import native_fields, validate
from ..notifier import market_label
from . import confidence
from .compare import Comparison, ShadowGuard, current_rss_mb, labels, profile_label, sb_sig, summarize

log = logging.getLogger("surebet.inspector")
SCAN_SEC = 2.0
KEEP_INVALID_SEC = 600.0
KEEP_INVALID_MAX = 200
RUN_SAVE_SEC = 30.0
PROMOTE_MIN_INPUTS = 20
PROMOTE_MIN_COVERAGE = 0.5
STORE_KEY = {"A": "production", "B": "shadow"}


@dataclass
class Phase:
    live: bool
    exports: list
    options: dict
    max_age: float | None


@dataclass
class Input:
    """Nemenný vstup jedného cyklu: obe dráhy počítajú z rovnakých exportov, registra aj času `now`."""
    seq: int
    now: float
    evidence: object
    eligibility: dict
    family: dict
    phases: dict
    events: dict
    witnesses: dict
    observed: dict
    revision: dict
    _cache: dict = field(default_factory=dict)

    def natives(self, live: bool):
        key = ("natives", live)
        if key not in self._cache:
            self._cache[key] = confidence.witness_events(self.witnesses.get(live, ()))
        return self._cache[key]

    def observed_index(self, live: bool) -> dict:
        key = ("observed", live)
        if key not in self._cache:
            self._cache[key] = confidence.stamp_index(self.observed[live])
        return self._cache[key]

    def labels(self):
        if "labels" not in self._cache:
            self._cache["labels"] = labels(self.phases)
        return self._cache["labels"]


@dataclass
class Check:
    """Kontrola po výpočte, spoločná pre obe dráhy: rovnaký čas, register a snímka hubu."""
    at: float
    evidence: object
    snapshot: object
    same_registry: bool
    family: dict
    _stamps: dict = field(default_factory=dict)

    def stamps(self, live: bool) -> dict:
        if live not in self._stamps:
            rows = confidence.witness_snapshot(self.snapshot, self.family)
            for phase in (False, True):
                self._stamps[phase] = confidence.stamp_index(confidence.stamp(rows[phase]))
        return self._stamps[live]


@dataclass
class Computation:
    found: list
    counts: dict
    observed: set = field(default_factory=set)
    resolved: dict = field(default_factory=dict)
    plans: dict = field(default_factory=dict)
    sigs: dict = field(default_factory=dict)


class Lane:
    """Výpočet jedného profilu: vlastné pamäte párovania/kandidátov a vlastné životné cykly príležitostí."""

    def __init__(self, search: "ArbSearch", key: str, profile: dict):
        self.search, self.key, self.profile = search, key, profile
        self.params = profile["params"]
        self.rules = confidence.Rules.from_params(self.params)
        self.opps: dict[str, dict] = {}
        self._active: dict = {}
        self._candidates = confidence.CandidateMemo()
        self._match = {False: MatchMemo(), True: MatchMemo()}
        self._diagnostic_stamps: dict = {}
        self._diagnostic_revision = None
        self._diagnostic_family = None
        self.last_run = None
        self.runs = 0
        self.error: str | None = None
        self.last_counts: dict = {}
        self.last_input: dict | None = None

    # ------------------------------------------------------------------ výpočet (len nad vstupom)

    def compute(self, inp: Input) -> Computation:
        counts = {"prematch": 0, "live": 0, "events": dict(inp.events), "identity_decisions": {}, "diagnostic": {}}
        comp = Computation([], counts)
        if not self.params["diagnostic"]:
            counts["diagnostic_disabled"] = True
        for live, ph in inp.phases.items():
            phase = "live" if live else "prematch"
            resolved = resolve_verified(ph.exports, evidence=inp.evidence, memo=self._match[live],
                                        spelling=self.params["spelling_tolerance"],
                                        anchor_bridge=self.params.get("anchor_bridge", False))
            comp.resolved[live] = resolved
            counts["identity_decisions"][phase] = resolved.decisions[:200]
            ops = classify_opportunities(resolved.confirmed, **ph.options)
            comp.found += [(sb, live, ph.max_age, None) for sb in ops.confirmed + ops.provisional]
            if not self.params["diagnostic"]:
                continue
            comp.observed.add(live)
            plan = self._candidates.get(live, ph.exports, inp.evidence, resolved, inp.family, inp.now,
                                        inp.witnesses.get(live, ()), inp.observed[live], rules=self.rules,
                                        natives=lambda live=live: inp.natives(live))
            comp.plans[live] = plan
            diag = counts["diagnostic"][phase] = dict(plan.counts, opportunities=0, candidates=0,
                                                      stamp_changed=0, native_invalid=0, below_threshold=0)
            if plan.groups:
                before = len(comp.found)
                for sb, rating, native in ArbSearch._diagnostic_opps(ph.exports, resolved, plan, ph.options):
                    if rating["score"] < self.params["min_confidence"]:
                        diag["below_threshold"] += 1
                        comp.sigs[sb_sig(sb)] = {"stage": "below_threshold", "verified": False,
                                                 "score": rating["score"], "members": list(sb.event.members)}
                        continue
                    comp.found.append((sb, live, ph.max_age, (rating, native)))
                diag["candidates"] = len(comp.found) - before   # matematicky ziskové nad min. maržou a prahom
        return comp

    # ------------------------------------------------------------------ kontrola a životný cyklus (pod zámkom)

    def apply(self, comp: Computation, inp: Input, check: Check) -> list[dict]:
        """Kontrola výsledku v spoločnom okamihu `check`; vráti zmenené záznamy (nové, iný zisk, ukončené)."""
        search, now, family, el, counts = self.search, inp.now, inp.family, inp.eligibility, comp.counts
        current, changes = set(), []
        self._active = {}
        phases = {live for _, live, _, diagnostic in comp.found if diagnostic is not None}
        self._diagnostic_stamps = {live: check.stamps(live) for live in phases} if check.same_registry else {}
        computed = {live: inp.observed_index(live) for live in comp.observed if live in self._diagnostic_stamps}
        checked = {}
        for sb, live, max_age, diagnostic in comp.found:
            sig = sb_sig(sb)
            members = list(sb.event.members)
            if diagnostic is None:
                why = search._block_reason(sb, check.evidence, check.at, max_age, family)
                if why is not None:
                    comp.sigs.setdefault(sig, {"stage": f"blocked:{why}", "verified": True, "score": 100,
                                               "members": members})
                    continue
                rating = search._verified_confidence(sb)
            else:
                rating, native = diagnostic
                diag = counts["diagnostic"]["live" if live else "prematch"]
                if live not in self._diagnostic_stamps or not confidence.same_members(
                        computed[live], self._diagnostic_stamps[live], sb.event.members):
                    diag["stamp_changed"] += 1          # hlavičky členov sa zmenili počas výpočtu
                    comp.sigs.setdefault(sig, {"stage": "stamp_changed", "verified": False,
                                               "score": rating["score"], "members": members})
                    continue
                if not confidence.native_valid(sb, native, check.at, max_age, search.hub.current_fixture, checked):
                    diag["native_invalid"] += 1         # natívna cena/autorita už nesedí
                    comp.sigs.setdefault(sig, {"stage": "native_invalid", "verified": False,
                                               "score": rating["score"], "members": members})
                    continue
                diag["opportunities"] += 1
            comp.sigs[sig] = {"stage": "accepted", "verified": diagnostic is None, "score": rating["score"],
                              "members": members}
            counts["live" if live else "prematch"] += 1
            rec = search._record(sb, live, max_age, now, family, rating, diagnostic is not None)
            old = self.opps.get(rec["key"])
            if old is not None:
                rec["first_seen"] = old["first_seen"]
                rec["best_profit"] = max(old.get("best_profit", 0), rec["profit"])
                rec["changes"] = old.get("changes", 0) + (old["profit"] != rec["profit"])
                if old["state"] == "active":
                    rec["active_since"] = old["active_since"]
            rec.update(sig=sig, lane=self.key, input_seq=inp.seq, checked_at=check.at)
            if old is None or old["state"] != "active" or old["profit"] != rec["profit"]:
                changes.append(rec)
            self.opps[rec["key"]] = rec
            current.add(rec["key"])
            self._active[rec["key"]] = (sb, max_age, None if diagnostic is None else native)
        for key, opp in self.opps.items():
            if key not in current and opp["state"] == "active":
                opp.update(state="invalid", invalid_at=now, identity_verified=False,
                           reason=el["reason"] if not el["ok"] else search._why(opp, now))
                changes.append(opp)
        self._prune(now)
        self._diagnostic_revision = check.evidence.revision
        self._diagnostic_family = family
        self.last_run, self.runs, self.error, self.last_counts = now, self.runs + 1, None, counts
        self.last_input = {"seq": inp.seq, "digest": inp.revision["digest"], "at": inp.now}
        if self.key == "A" and search.overlap_producer is not None:
            try:
                verified_events = [ev for r in comp.resolved.values() for ev in r.confirmed]
                diag_cands = [g for p in comp.plans.values() for g in p.groups]
                active_sbs = [sb for sbs in comp.sbs.values() for sb in sbs]
                search.overlap_producer.build_and_publish(
                    verified_events=verified_events,
                    diagnostic_candidates=diag_cands,
                    active_surebets=active_sbs,
                    registry_revision=str(inp.revision.get("digest") or ""),
                    now=now,
                )
            except Exception:
                log.warning("publikovanie overlap snapshotu zlyhalo", exc_info=True)
        return changes

    def _prune(self, now: float) -> None:
        for key in [k for k, o in self.opps.items()
                    if o["state"] != "active" and now - o["invalid_at"] > KEEP_INVALID_SEC]:
            del self.opps[key]
        gone = sorted((o for o in self.opps.values() if o["state"] != "active"), key=lambda o: o["invalid_at"])
        for o in gone[:max(0, len(gone) - KEEP_INVALID_MAX)]:
            del self.opps[o["key"]]

    def close_all(self, now: float, reason: str, *, censored: bool = False) -> list[dict]:
        """Ukončí aktívne výskyty (chyba, pauza tieňa, zmena profilu); censored = životnosť sa nezapočíta."""
        changes = []
        for opp in self.opps.values():
            if opp["state"] == "active":
                opp.update(state="invalid", invalid_at=now, reason=reason, identity_verified=False,
                           censored=censored)
                changes.append(opp)
        self._active.clear()
        return changes

    def revalidate(self, now: float, evidence, family: dict, stamps_for) -> list[dict]:
        """Bodová kontrola aktívnych príležitostí pri čítaní stavu (rovnaká snímka pre obe dráhy)."""
        search, changes, checked = self.search, [], {}
        stamps = stamps_for() if (self._active and family == self._diagnostic_family
                                  and evidence.revision == self._diagnostic_revision) else {}
        for key, (sb, max_age, native) in list(self._active.items()):
            fam = {l["bookmaker"]: l["family"] for l in self.opps[key]["legs"]}
            if native is None:
                why = search._block_reason(sb, evidence, now, max_age, fam)
            elif (now < self.last_run or sb.event.live not in stamps or not confidence.same_members(
                    self._diagnostic_stamps.get(sb.event.live, {}), stamps[sb.event.live], sb.event.members)):
                why = "zmenili sa dôkazy alebo konkurenti párovania"
            elif ((not sb.event.live and any(native[mid].start.timestamp() <= now for mid in sb.event.members))
                  or not confidence.native_valid(sb, native, now, max_age, search.hub.current_fixture, checked)):
                why = "natívna noha už nie je aktuálna"
            else:
                why = None
            if why is not None:
                self.opps[key].update(state="invalid", invalid_at=now, reason=f"{why}: {search._why(self.opps[key], now)}",
                                      identity_verified=False)
                del self._active[key]
                changes.append(self.opps[key])
            else:
                self.opps[key]["identity_valid_until"] = sb.identity_valid_until
        return changes

    def view(self, running: bool) -> list[dict]:
        opps = []
        for row in sorted(self.opps.values(), key=lambda o: (o["state"] != "active", -o["profit"])):
            verified = running and row["state"] == "active" and row["identity_verified"]
            actionable = verified and row["settlement"] == "verified" and row["klass"] == "confirmed"
            view = dict(row, identity_verified=verified, actionable=actionable)
            if not verified and not row["identity_provisional"]:
                view["match_confidence"] = {"score": None, "pairs": []}
            if not actionable:
                view["stake"] = None
                view["legs"] = [
                    dict(
                        leg,
                        stake=None,
                        link=None,
                        deep_link={
                            "schema": deeplink.SCHEMA,
                            "bookmaker": leg["bookmaker"],
                            "native_event_id": leg.get("fixture") or "",
                            "native_market_id": leg.get("market_id"),
                            "native_selection_id": leg.get("selection_id"),
                            "event_url": None,
                            "market_url": None,
                            "betslip_url": None,
                            "prefill_params": {},
                            "best_navigation_url": None,
                            "capabilities": None,
                            "limitations": ["unverified_or_not_actionable"],
                        },
                    )
                    for leg in row["legs"]
                ]
            opps.append(view)
        return opps


class ArbSearch:
    def __init__(self, hub, clock=time.time, interval: float = SCAN_SEC, *, profiles=None, history=None, guard=None,
                 overlap_producer=None):
        self.hub, self._clock, self.interval = hub, clock, interval
        self.overlap_producer = overlap_producer
        self._lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.running = False
        self.params: dict = {}
        self.profiles = profiles if profiles is not None else match_profiles.ProfileStore(None, clock)
        self.history = history
        self.guard = guard if guard is not None else ShadowGuard(clock=clock)
        self.compare = Comparison(clock)
        self.started_at = self.stopped_at = None
        self.error: str | None = None
        self._seq = 0
        self._saved_run = 0.0
        self._state_rev = None
        self.lanes: dict[str, Lane] = {}
        self._sync(self.profiles.snapshot(), self._clock())

    # spätná kompatibilita: produkčná dráha A
    @property
    def opps(self) -> dict:
        return self.lanes["A"].opps

    @property
    def last_counts(self) -> dict:
        return self.lanes["A"].last_counts

    @property
    def last_run(self):
        return self.lanes["A"].last_run

    @property
    def runs(self) -> int:
        return self.lanes["A"].runs

    # ------------------------------------------------------------------ profily a behy porovnania

    def _sync(self, state: dict, now: float) -> None:
        """Dráhy podľa súboru profilov (pod zámkom alebo v konštruktore). Zmena = nový beh porovnania."""
        changes = []
        lanes = {}
        for key in ("A", "B"):
            if key == "B" and not state["compare"]["enabled"]:
                old = self.lanes.get("B")
                if old is not None:
                    changes += [("B", o) for o in old.close_all(now, "porovnanie A/B vypnuté", censored=True)]
                continue
            prof, old = state[STORE_KEY[key]], self.lanes.get(key)
            if old is not None and old.profile["digest"] == prof["digest"]:
                old.profile = prof
                lanes[key] = old
            else:
                if old is not None:
                    changes += [(key, o) for o in old.close_all(
                        now, f"profil sa zmenil (v{old.profile['version']} → v{prof['version']})", censored=True)]
                lanes[key] = Lane(self, key, prof)
        self._finish(changes, None)            # ešte so starými dráhami: história nesie pôvodnú verziu profilu
        self.lanes = lanes
        if self.compare.run is not None and state["revision"] != self._state_rev:
            self._end_run(now)
            self._begin_run(state, now)
        self._state_rev = state["revision"]

    def _begin_run(self, state: dict, now: float) -> None:
        with self._stats_lock:
            self.compare.begin(state, now, list(self.lanes))
        self._save_run(now, force=True)

    def _end_run(self, now: float) -> None:
        with self._stats_lock:
            record = self.compare.end(now)
        if record is not None and self.history is not None:
            self.history.save_run(record)

    def _save_run(self, now: float, force: bool = False) -> None:
        if self.history is None or (not force and now - self._saved_run < RUN_SAVE_SEC):
            return
        with self._stats_lock:
            record = self.compare.record(now)
        if record is not None:
            self.history.save_run(record)
        self._saved_run = now

    def _meta(self, lane: Lane, input_info: dict | None) -> dict:
        run = self.compare.run
        return {"lane": lane.key, "profile": profile_label(lane.profile),
                "config_revision": run["config_revision"] if run else self.profiles.state["revision"],
                "input": input_info or {"seq": None, "digest": None, "at": None}}

    def _finish(self, changes: list[tuple[str, dict]], input_info: dict | None) -> None:
        """Ukončené výskyty do štatistík životnosti, všetky zmeny do histórie (obe dráhy oddelene)."""
        if not changes:
            return
        with self._stats_lock:
            for key, opp in changes:
                if opp["state"] != "active":
                    self.compare.closed(key, opp)
            run = self.compare.run["id"] if self.compare.run else "-"
        if self.history is not None:
            rows = []
            for key, opp in changes:
                lane = self.lanes.get(key)
                meta = self._meta(lane, input_info if input_info is not None else lane.last_input) if lane else \
                    {"lane": key, "profile": None, "config_revision": None, "input": {"seq": None, "digest": None}}
                if meta["profile"] is None:
                    meta["profile"] = {"name": None, "version": None, "digest": None}
                rows.append((key, run, opp, meta))
            self.history.write(rows)

    def set_profile(self, lane: str, name: str, params: dict | None, preset: str | None = None) -> dict:
        if preset is not None and params is None:
            name, params = match_profiles.PRESETS[preset]
        state = (self.profiles.set_production if lane == "A" else self.profiles.set_shadow)(name, params, preset)
        with self._lock:
            self._sync(state, self._clock())
        return state

    def set_compare(self, enabled: bool | None = None, max_cpu_share: float | None = None) -> dict:
        state = self.profiles.set_compare(enabled, max_cpu_share)
        with self._lock:
            self._sync(state, self._clock())
        return state

    def promote_check(self) -> dict:
        state, now = self.profiles.snapshot(), self._clock()
        reasons = []
        if not state["compare"]["enabled"] or "B" not in self.lanes:
            reasons.append("porovnanie A/B nie je zapnuté")
        if state["shadow"]["digest"] == state["production"]["digest"]:
            reasons.append("profil B je zhodný s produkciou")
        with self._stats_lock:
            rec = self.compare.record(now)
        evidence = None
        if rec is None or rec.get("comparison") is None:
            reasons.append("nebeží beh porovnania s aktuálnymi profilmi (spustite hľadanie)")
        else:
            la, lb, cmp = rec["lanes"]["A"], rec["lanes"]["B"], rec["comparison"]
            if cmp["common_inputs"] < PROMOTE_MIN_INPUTS:
                reasons.append(f"spoločných vstupov {cmp['common_inputs']} < {PROMOTE_MIN_INPUTS}")
            if lb["errors"]:
                reasons.append(f"tieň mal v behu {lb['errors']} chýb výpočtu")
            if lb["coverage"] is not None and lb["coverage"] < PROMOTE_MIN_COVERAGE:
                reasons.append(f"tieň spracoval len {lb['coverage']:.0%} vstupov produkcie")
            fa = la["labels"]["all"]["verified"]["fp"]
            fb = lb["labels"]["all"]["verified"]["fp"]
            if fb > fa:
                reasons.append(f"overené páry B majú viac chybných štítkov ako A ({fb} > {fa})")
            evidence = {"run": rec["id"], "common_inputs": cmp["common_inputs"], "coverage_b": lb["coverage"],
                        "labels": {"A": la["labels"]["all"], "B": lb["labels"]["all"]},
                        "opportunities": cmp["opportunities"], "matches": cmp["matches"]}
        if state["shadow"]["verified_digest"] != state["production"]["verified_digest"]:
            cons = self.consistency(state, now)
            if cons is None:
                reasons.append("súbor profilov nie je zdieľaný so scannerom (MATCH_PROFILES_FILE)")
            elif not cons["ok"]:
                reasons.append(f"scanner: {cons['reason']}")
        return {"ok": not reasons, "reasons": reasons, "evidence": evidence}

    def promote(self) -> tuple[bool, dict]:
        check = self.promote_check()
        if not check["ok"]:
            return False, check
        state = self.profiles.promote(json.dumps(check["evidence"], ensure_ascii=False, default=str))
        with self._lock:
            self._sync(state, self._clock())
        return True, check

    def rollback(self) -> dict:
        state = self.profiles.rollback()
        with self._lock:
            self._sync(state, self._clock())
        return state

    def clear_history(self, lanes: list[str]) -> int:
        if self.history is None:
            raise ValueError("história príležitostí nie je zapnutá (chýba --history-dir)")
        return self.history.clear(lanes)

    def resource_summary(self) -> dict:
        """Ploché metriky dráh pre prevádzkový monitoring (`/api/ops` → quality.resources.processing)."""
        now = self._clock()
        with self._stats_lock:
            rec = self.compare.record(now)
        out = {"arb_running": self.running, "arb_shadow_enabled": "B" in self.lanes,
               "arb_shadow_paused": (self.guard.paused or "")[:64] or None}
        for key, lane in ((rec or {}).get("lanes") or {}).items():
            out[f"arb_{key.lower()}_cpu_share"] = lane["cpu"]["share"]
            out[f"arb_{key.lower()}_seconds_p50"] = lane["seconds"]["p50"]
            out[f"arb_{key.lower()}_lag_p50"] = lane["lag"]["p50"]
            out[f"arb_{key.lower()}_coverage"] = lane["coverage"]
        return out

    def consistency(self, state: dict, now: float) -> dict | None:
        if self.profiles.path is None:
            return None
        return match_profiles.consistency(state, match_profiles.read_ack(self.profiles.path), now)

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
            now = self._clock()
            self._end_run(now)           # nové parametre výpočtu = nový beh štatistík
            self.running, self.started_at, self.stopped_at, self.error = True, now, None, None
            self._begin_run(self.profiles.snapshot(), now)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True, name="inspector-arb")
                self._thread.start()
        self._wake.set()
        return True, "spustené"

    def stop(self) -> None:
        with self._lock:
            if self.running:
                self.running, self.stopped_at = False, self._clock()
                self._end_run(self.stopped_at)
        self._wake.set()

    def _loop(self) -> None:
        while True:
            with self._lock:
                if not self.running:
                    self._thread = None
                    return
            spent = 0.0
            try:
                spent = self.run_once()
            except Exception as e:  # noqa: BLE001 – chyba výpočtu nesmie zhodiť inšpektor; je vidno v UI
                log.exception("arbitráž inšpektora zlyhala")
                self.error = f"{type(e).__name__}: {e}"
                now = self._clock()
                with self._lock:
                    changes = [(k, o) for k, ln in self.lanes.items() for o in ln.close_all(now, "chyba výpočtu")]
                    self._finish(changes, None)
                with self._stats_lock:
                    self.compare.failed("A", self.error)
            self._save_run(self._clock())
            # tieň beží v čase, ktorý by A inak čakala – A sa oneskorí len o to, čo B presiahne interval
            self._wake.wait(max(0.0, self.interval - spent))
            self._wake.clear()

    # ------------------------------------------------------------------ výpočet

    def _input(self) -> Input:
        now = self._clock()
        evidence = evidence_snapshot(now=now)                 # I/O registra: nikdy pod zámkom
        self._seq += 1
        phases, events, witnesses = {}, {}, {}
        with self.hub.snapshot(now) as snapshot:              # jeden lokálny okamih pre celý výpočet
            el = self.eligibility()
            family = {bk: fam for fam, members in el["families"].items() for bk in members}   # raz za cyklus
            if el["ok"]:
                witnesses = confidence.witness_snapshot(snapshot, family) if evidence.available else {}
                for live in (False, True):
                    sports = frozenset(config.LIVE_SPORTS) if live and config.LIVE_SPORTS else None
                    exports, families = [], set()
                    for bk in family:
                        evs, _report = self.hub.export(bk, live, now, sports)
                        events[f"{bk}/{'live' if live else 'prematch'}"] = len(evs)
                        if evs:
                            exports.append(evs)
                            families.add(family[bk])
                    if len(families) < 2:
                        continue
                    min_p = self.params.get("min_profit")
                    if min_p is None:
                        min_p = config.LIVE_MIN_PROFIT if live else config.MIN_PROFIT
                    max_age = (config.LIVE_MAX_AGE_SEC if live else config.MAX_ODDS_AGE_MIN * 60) or None
                    options = dict(total_stake=self.params.get("stake") or config.TOTAL_STAKE, min_profit=min_p,
                                   max_profit=config.LIVE_MAX_PROFIT if live else config.MAX_PROFIT,
                                   max_age_sec=max_age, round_to=config.STAKE_ROUND, family=family.__getitem__,
                                   now=now)
                    phases[live] = Phase(live, exports, options, max_age)
            versions = {bk: self.hub.version(bk) for bk in sorted(family)}
        observed = {live: confidence.stamp(witnesses.get(live, ())) for live in phases}
        revision = {"seq": self._seq, "at": now, "registry": evidence.revision, "books": versions}
        revision["digest"] = hashlib.sha256(json.dumps(revision, sort_keys=True, default=str).encode()).hexdigest()[:12]
        return Input(self._seq, now, evidence, el, family, phases, events, witnesses, observed, revision)

    def _check(self, inp: Input) -> Check:
        checked_at = self._clock()
        final = evidence_snapshot(now=checked_at)             # I/O registra: pred zámkom aj pred kontrolami
        with self.hub.snapshot(checked_at) as snapshot:
            pass                                               # snímka sa ponechá pre obe dráhy
        return Check(checked_at, final, snapshot, inp.evidence.revision == final.revision, inp.family)

    def _lane_run(self, lane: Lane, inp: Input, check: Check | None, run_id: str | None) -> tuple:
        started, cpu, rss = time.perf_counter(), time.thread_time(), current_rss_mb()
        comp = lane.compute(inp)
        if check is None:
            check = self._check(inp)
        with self._lock, self.hub.snapshot(reuse=check.snapshot):
            changes = lane.apply(comp, inp, check)
            active = len(lane._active)
        rss_after = current_rss_mb()
        metrics = {"seconds": time.perf_counter() - started, "cpu": time.thread_time() - cpu,
                   "done_at": self._clock(), "rss": rss_after,
                   "rss_delta": round(rss_after - rss, 1) if rss is not None and rss_after is not None else None}
        info = {"seq": inp.seq, "digest": inp.revision["digest"], "at": inp.now, "checked_at": check.at}
        self._finish([(lane.key, o) for o in changes], info)
        summary = summarize(lane.key, inp.seq, lane.params, comp)
        with self._stats_lock:
            self.compare.processed(lane.key, inp, summary, metrics, active, comp.counts, run_id)
        return check, summary, metrics

    def run_once(self) -> float:
        """Jeden vstup: A vždy, potom B (ak je zapnuté a stráž dovolí). Vráti čas strávený tieňom."""
        inp = self._input()
        if self.compare.run is None:           # run_once bez start() (testy, offline replay) má tiež štatistiky
            self._begin_run(self.profiles.snapshot(), inp.now)
        run_id = self.compare.run["id"]        # vstup rozpracovaný cez hranicu behu sa nezapočíta
        check, summary_a, metrics_a = self._lane_run(self.lanes["A"], inp, None, run_id)
        lane_b = self.lanes.get("B")
        if lane_b is None:
            return 0.0
        now = self._clock()
        run = self.compare.run
        ok, why, kind = self.guard.decide(now, metrics_a["done_at"] - inp.now,
                                          self.profiles.state["compare"]["max_cpu_share"],
                                          run["started"] if run else now)
        if not ok:
            with self._stats_lock:
                self.compare.gap(inp.seq, why, kind, now, run_id)
            if kind == "pause":
                with self._lock:
                    changes = lane_b.close_all(now, f"tieň pozastavený: {why}", censored=True)
                self._finish([("B", o) for o in changes], None)
            return 0.0
        try:
            _check, summary_b, metrics_b = self._lane_run(lane_b, inp, check, run_id)
        except Exception as e:  # noqa: BLE001 – chyba tieňa nesmie ovplyvniť produkčnú dráhu
            log.exception("tieňová dráha B zlyhala")
            lane_b.error = f"{type(e).__name__}: {e}"
            now = self._clock()
            with self._lock:
                changes = lane_b.close_all(now, "chyba výpočtu tieňa", censored=True)
            self._finish([("B", o) for o in changes], None)
            with self._stats_lock:
                self.compare.failed("B", lane_b.error)
                self.compare.gap(inp.seq, f"chyba výpočtu tieňa: {lane_b.error}", "error", now, run_id)
            return 0.0
        self.guard.note_run(metrics_b["done_at"], metrics_b["cpu"])
        with self._stats_lock:
            self.compare.common(inp, summary_a, summary_b, run_id)
        return metrics_b["seconds"]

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
                yield sb, {"score": score, "pairs": [asdict(p) for p in pairs]}, native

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
        is_verified = (not diagnostic) and bool(sb.identity_verified)
        for leg in sb.legs:
            fields = native_fields(leg)
            src, mid, sid, fid = (fields.get(k) for k in ("source", "market_id", "selection_id", "fixture"))
            current = self.hub.current_fixture(leg.bookmaker, src, fid, now, market_id=mid) if src else None
            fx = current[0] if current else None
            m = next((x for x in fx.markets if x.id == mid), None) if fx else None
            s = next((x for x in m.selections if x.id == sid), None) if m else None
            if fx is not None:
                dl_obj = deeplink.resolve_deep_link(fx, leg.bookmaker, market=m, selection=s, verified=is_verified)
                dl = dl_obj.as_dict()
            else:
                dl = {
                    "schema": deeplink.SCHEMA,
                    "bookmaker": leg.bookmaker,
                    "native_event_id": fid or "",
                    "native_market_id": mid,
                    "native_selection_id": sid,
                    "event_url": None,
                    "market_url": None,
                    "betslip_url": None,
                    "prefill_params": {},
                    "best_navigation_url": None,
                    "capabilities": None,
                    "limitations": ["fixture_unavailable"],
                }
            legs.append({"outcome": leg.outcome, "bookmaker": leg.bookmaker, "family": family.get(leg.bookmaker),
                         "price": leg.price, "stake": leg.stake, "link": leg.link, "updated": leg.updated,
                         "event_link": fx.url if fx else None,
                         "deep_link": dl,
                         **fields,
                         "event_name": fx.name if fx else None, "market_name": m.name if m else None,
                         "selection_name": s.name if s else None, "type_id": m.type_id if m else None,
                         "semantics": asdict(m.semantics) if m is not None and m.semantics else None})
        ev = sb.event
        sems = [l["semantics"] for l in legs if l["semantics"]]
        anom = consistency.evaluate_price_anomalies(sb, now=now)
        return {"key": sb.key, "live": live, "market": sb.market, "label": market_label(sb.market),
                "identity_verified": sb.identity_verified, "settlement": sb.settlement, "klass": sb.klass,
                "identity_provisional": diagnostic, "match_confidence": rating,
                "identity_valid_until": sb.identity_valid_until,
                "pending_recheck": anom.requires_recheck,
                "anomalies": anom.to_dict(),
                "profit": round(sb.profit_pct, 3), "best_profit": round(sb.profit_pct, 3), "stake": sb.total_stake,
                "event": {"id": ev.id, "sport": ev.sport, "league": ev.league, "home": ev.home, "away": ev.away,
                          "start": ev.start.timestamp(), "live": ev.live, "score": ev.score, "clock": ev.clock},
                "legs": legs, "max_age": max_age, "first_seen": now, "active_since": now, "last_seen": now,
                "state": "active", "reason": None, "invalid_at": None, "changes": 0,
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

    # ------------------------------------------------------------------ stav pre API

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
        changes = []
        with self.hub.snapshot(now) as snapshot:
            el = self.eligibility()
            family = {bk: fam for fam, members in el["families"].items() for bk in members}
            cache = {}

            def stamps_for():
                if "rows" not in cache:
                    rows = confidence.witness_snapshot(snapshot, family)
                    cache["rows"] = {live: confidence.stamp_index(confidence.stamp(rows[live])) for live in (False, True)}
                return cache["rows"]

            for key, lane in self.lanes.items():
                changes += [(key, o) for o in lane.revalidate(now, evidence, family, stamps_for)]
        self._finish(changes, None)
        lane_a, lane_b = self.lanes["A"], self.lanes.get("B")
        state = self.profiles.snapshot()
        with self._stats_lock:
            comparison = self.compare.view(now)
        return {"now": now, "running": self.running, "params": self.params,
                "started_at": self.started_at, "stopped_at": self.stopped_at, "last_run": lane_a.last_run,
                "runs": lane_a.runs, "error": self.error or lane_a.error, "counts": lane_a.last_counts,
                "eligibility": el, "opportunities": lane_a.view(self.running),
                "lanes": {key: {"profile": lane.profile, "last_run": lane.last_run, "runs": lane.runs,
                                "error": lane.error, "counts": lane.last_counts, "last_input": lane.last_input,
                                "opportunities": lane.view(self.running) if key == "B" else None}
                          for key, lane in self.lanes.items()},
                "comparison": comparison,
                "profiles": {"state": state, "error": self.profiles.error, "path": self.profiles.path,
                             "params": {k: {"default": v[0], "min": v[1], "max": v[2], "layer": v[3], "label": v[4]}
                                        for k, v in match_profiles.PARAMS.items()},
                             "presets": {k: {"name": n, "params": match_profiles.normalize(p)}
                                         for k, (n, p) in match_profiles.PRESETS.items()},
                             "scanner": self.consistency(state, now),
                             "shadow_running": lane_b is not None and self.running},
                "guard": self.guard.view(),
                "history": self.history.stats() if self.history is not None else None,
                "config": {"min_profit": config.MIN_PROFIT, "live_min_profit": config.LIVE_MIN_PROFIT,
                           "stake": config.TOTAL_STAKE, "round_to": config.STAKE_ROUND,
                           "max_age_prematch_sec": config.MAX_ODDS_AGE_MIN * 60 or None,
                           "max_age_live_sec": config.LIVE_MAX_AGE_SEC or None,
                           "live_sports": list(config.LIVE_SPORTS)}}
