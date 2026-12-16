"""Porovnanie A/B profilov párovania v Inspectore: štatistiky behu, rozdiely, vysvetlenia, štítky a stráž zdrojov.

Obe dráhy počítajú z toho istého vstupu (`arb.Input`) a kontrolujú v tom istom okamihu (`arb.Check`), preto
rozdiel výsledkov pri rovnakom vstupe spôsobujú len parametre profilu alebo zloženie skupiny. Porovnávajú sa
iba vstupy, ktoré spracovali obe dráhy (`common`); vynechané vstupy tieňa sú zapísané ako medzery.

Štítok správnosti (nezávislý od skórovania) je rovnaké Betradar ID zápasu v natívnych referenciách: FortunaSK a
Tipos `sportradar`, NikeSK `nike-betradar`, Synottip `synottip-statistics`. Páry s NikeSK alebo Synottip sú
nezávislé aj od overenej cesty (ich ID nie sú dôveryhodné kotvy); páry FortunaSK–Tipos môže overená cesta použiť
ako kotvu, preto sa vykazujú zvlášť. Vyšší počet príležitostí nie je lepšia presnosť párovania.
"""
from __future__ import annotations

import re
import time
import zlib
from collections import Counter, deque
from dataclasses import dataclass, replace
from functools import partial
from itertools import combinations

from ..publication import native_fields
from ..server import collection_guard
from . import confidence

LABEL_NS = {"FortunaSK": "sportradar", "Tipos": "sportradar", "NikeSK": "nike-betradar",
            "Synottip": "synottip-statistics"}
INDEPENDENT_BOOKS = frozenset({"NikeSK", "Synottip"})
SET_MAX = 200_000               # rozlíšené kľúče jedného behu; nad tým sa ďalšie nepočítajú (`truncated`)
ITEMS_MAX = 100                 # konkrétne rozdiely posledného spoločného vstupu v API
EXPLAIN_MAX = 300               # vysvetlené rozdiely na vstup; zvyšok sa počíta ako „limit“
GAPS_MAX = 200
SAMPLES = 500
LIFETIMES = 2000
ASSESSMENT_PARAMS = ("containment_tiers", "anchor_substitution", "orientation_dominance", "window_sec")

CAUSE_LABELS = {
    "spelling_tolerance": "iný zápis mien pri spoločnej kotve (overená vrstva)",
    "diagnostic": "neoverení kandidáti zapnutí/vypnutí",
    "min_confidence": "prah istoty neovereného páru",
    "containment_tiers": "skrátený/predĺžený názov tímu",
    "anchor_substitution": "kotva nahradí meno jednej strany",
    "orientation_dominance": "silnejšie poradie strán",
    "witness_veto": "svedok bez cien blokuje skupinu",
    "window_sec": "okno odchýlky výkopu",
    "group": "iné zloženie skupiny (nepriamy dôsledok pravidiel pri inom zápase)",
    "check": "kontrola po výpočte (natívna cena/hlavička)",
    "unexplained": "nevysvetlené",
    "limit": "nad limit vysvetlení na vstup",
}


def current_rss_mb() -> float | None:
    """Aktuálna (nie najvyššia) pamäť procesu z /proc/self/status; bez /proc None."""
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _sig(market: str, legs) -> str:
    return market + "|" + "|".join(sorted(f"{b}:{o}:{f}:{m}:{s}" for b, o, f, m, s in legs))


def sb_sig(sb) -> str:
    """Identita príležitosti nezávislá od dráhy: trh + presné natívne nohy (nie zloženie skupiny)."""
    legs = []
    for leg in sb.legs:
        f = native_fields(leg)
        legs.append((leg.bookmaker, leg.outcome, f.get("fixture"), f.get("market_id"), f.get("selection_id")))
    return _sig(sb.market, legs)


def rec_sig(rec: dict) -> str:
    return _sig(rec["market"], ((l["bookmaker"], l["outcome"], l.get("fixture"), l.get("market_id"),
                                 l.get("selection_id")) for l in rec["legs"]))


class BoundedSet:
    __slots__ = ("items", "truncated")

    def __init__(self):
        self.items, self.truncated = set(), False

    def add(self, item) -> None:
        if item in self.items:
            return
        if len(self.items) >= SET_MAX:
            self.truncated = True
            return
        self.items.add(item)

    def update(self, items) -> None:
        for item in items:
            self.add(item)

    def __len__(self):
        return len(self.items)


def _pct(values, q: float):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3)


# ---------------------------------------------------------------------------------------------- súhrn dráhy


@dataclass
class Summary:
    """Ľahký výsledok jednej dráhy na jednom vstupe (bez kópií zápasov) – na porovnanie a vysvetlenie."""
    lane: str
    seq: int
    params: dict
    pairs: dict                     # (a, b) -> ("verified", 100) | ("diagnostic", skóre)
    sigs: dict                      # sig -> {"stage", "verified", "score", "members"}
    decisions: dict                 # člen -> [(dôvod, výsledok, členovia)]
    plans: dict                     # fáza -> confidence.Candidates
    candidates: int = 0             # posúdené páry (hrany grafu kandidátov)
    groups: int = 0
    verified_groups: int = 0
    lightweight: bool = False
    decision_counts: Counter | None = None
    verified_pairs_count: int | None = None
    unverified_pairs_count: int | None = None


def summarize(lane: str, seq: int, params: dict, comp, *, lightweight: bool = False) -> Summary:
    if lightweight:
        # Tieňová dráha B je vypnutá: vynechaj stavbu 10k+ slovníkov `pairs`/`decisions` aj retenciu `plans`,
        # ale zachovaj presné počty pre `LaneStats.last` a `LaneStats.decisions` vrátane vylúčenia už
        # overených párov pri 3-knihových diagnostických klikách obsahujúcich overenú 2-knihovú podmnožinu.
        verified_groups = verified_pairs = candidates = groups = unverified_pairs = 0
        dec_counts: Counter = Counter()
        verified_gid: dict[str, int | set[int]] = {}
        gid = 0
        for resolved in comp.resolved.values():
            for ev in resolved.confirmed:
                n = len(ev.members)
                if ev.identity_proof and n > 1:
                    verified_groups += 1
                    verified_pairs += n * (n - 1) // 2
                    gid += 1
                    for mid in ev.members:
                        prev = verified_gid.get(mid)
                        if prev is None:
                            verified_gid[mid] = gid
                        elif type(prev) is int:
                            if prev != gid:
                                verified_gid[mid] = {prev, gid}
                        else:
                            prev.add(gid)
            for dec in resolved.decisions:
                n_mem = len(dec["members"])
                if n_mem:
                    dec_counts[f"{dec['outcome']}:{dec['reasons'][0]}"] += n_mem
        for plan in comp.plans.values():
            candidates += plan.counts.get("pairs", 0)
            groups += len(plan.groups)
            if plan.groups:
                min_conf = params["min_confidence"]
                for _ids, gpairs in plan.groups:
                    for p in gpairs:
                        if p.score < min_conf:
                            continue
                        if verified_gid:
                            ga = verified_gid.get(p.a)
                            if ga is not None:
                                gb = verified_gid.get(p.b)
                                if gb is not None:
                                    if type(ga) is int and type(gb) is int:
                                        if ga == gb:
                                            continue
                                    else:
                                        sa = {ga} if type(ga) is int else ga
                                        sb = {gb} if type(gb) is int else gb
                                        if not sa.isdisjoint(sb):
                                            continue
                        unverified_pairs += 1
        return Summary(
            lane, seq, params, {}, dict(comp.sigs), {}, {},
            candidates, groups, verified_groups,
            lightweight=True, decision_counts=dec_counts,
            verified_pairs_count=verified_pairs, unverified_pairs_count=unverified_pairs,
        )
    pairs, decisions, sigs = {}, {}, {}
    verified_groups = candidates = groups = 0
    for live, resolved in comp.resolved.items():
        for ev in resolved.confirmed:
            if ev.identity_proof and len(ev.members) > 1:
                verified_groups += 1
                for a, b in combinations(sorted(ev.members), 2):
                    pairs[(a, b)] = ("verified", 100)
        for dec in resolved.decisions:
            for mid in dec["members"]:
                decisions.setdefault(mid, []).append((dec["reasons"][0], dec["outcome"], tuple(dec["members"])))
    for live, plan in comp.plans.items():
        candidates += plan.counts.get("pairs", 0)
        groups += len(plan.groups)
        for _ids, gpairs in plan.groups:
            for p in gpairs:
                key = tuple(sorted((p.a, p.b)))
                if key not in pairs and p.score >= params["min_confidence"]:
                    pairs[key] = ("diagnostic", p.score)
    for sig, info in comp.sigs.items():
        sigs[sig] = info
    return Summary(lane, seq, params, pairs, sigs, decisions, comp.plans, candidates, groups, verified_groups)


# ---------------------------------------------------------------------------------------------- štítky


def labels(phases) -> tuple[dict, set]:
    """(člen -> štítok, pozitívne páry rôznych stávkoviek so zhodným štítkom) zo všetkých exportovaných zápasov."""
    lab = {}
    for ph in phases.values():
        for events in ph.exports:
            for ev in events:
                book = ev.id.split(":", 1)[0]
                ref = ev.refs.get(LABEL_NS.get(book, ""))
                if ref:
                    lab[ev.id] = str(ref)
    by = {}
    for mid, ref in lab.items():
        by.setdefault(ref, []).append(mid)
    positives = {(a, b) for mids in by.values() for a, b in combinations(sorted(mids), 2)
                 if a.split(":", 1)[0] != b.split(":", 1)[0]}
    return lab, positives


def independent(pair) -> bool:
    return any(m.split(":", 1)[0] in INDEPENDENT_BOOKS for m in pair)


class LabelStats:
    """Presnosť/úplnosť párov dráhy proti štítkom ako mikropriemer cez spoločné vstupy: každý vstup sa vyhodnotí
    zvlášť a sčítajú sa počty. Zjednotenie párov cez celý beh by nestabilnému profilu (pár raz áno, raz nie)
    nadhodnotilo úplnosť. Rozlíšené chybné páry ostávajú na kontrolu."""

    SCOPES = ("all", "independent")

    def __init__(self):
        self.inputs = 0
        self.sums = {s: Counter() for s in self.SCOPES}
        self.false_seen = BoundedSet()
        self.false_pairs: deque = deque(maxlen=20)

    def add(self, pairs: dict, lab: dict, positives: set) -> None:
        self.inputs += 1
        for scope, filt in (("all", lambda p: True), ("independent", independent)):
            acc = self.sums[scope]
            acc["positives"] += sum(1 for p in positives if filt(p))
            for pair, (cls, score) in pairs.items():
                if not filt(pair):
                    continue
                a, b = pair
                if a in lab and b in lab:
                    if lab[a] == lab[b]:
                        acc[f"{cls}_tp"] += 1
                    else:
                        acc[f"{cls}_fp"] += 1
                        if scope == "all" and pair not in self.false_seen.items:
                            self.false_pairs.append({"pair": list(pair), "class": cls, "score": score,
                                                     "labels": [lab[a], lab[b]]})
                        if scope == "all":
                            self.false_seen.add(pair)
                if pair in positives:
                    acc["matched"] += 1

    def view(self) -> dict:
        def block(acc):
            out = {}
            for cls in ("verified", "diagnostic"):
                tp, fp = acc[f"{cls}_tp"], acc[f"{cls}_fp"]
                out[cls] = {"tp": tp, "fp": fp, "precision": round(tp / (tp + fp), 4) if tp + fp else None}
            tp = out["verified"]["tp"] + out["diagnostic"]["tp"]
            fp = out["verified"]["fp"] + out["diagnostic"]["fp"]
            pos, hit = acc["positives"], acc["matched"]
            out["all"] = {"tp": tp, "fp": fp, "precision": round(tp / (tp + fp), 4) if tp + fp else None,
                          "positives": pos, "matched": hit, "recall": round(hit / pos, 4) if pos else None}
            return out
        return {"inputs": self.inputs, **{s: block(self.sums[s]) for s in self.SCOPES},
                "false_pairs": list(self.false_pairs), "false_distinct": len(self.false_seen)}


# ---------------------------------------------------------------------------------------------- vysvetlenia


def _assess_class(res):
    if res is None:
        return ("none",)
    if res == ():
        return ("ambiguous",)
    return ("pair", res[0], res[1])


def _plain_assessment(ha, hb, witness_only, rules):
    """Bez cache: kontrafaktuálne sady pravidiel nesmú vytlačiť cache dráh A/B."""
    return confidence._assessment(ha, hb, witness_only=witness_only, rules=rules,
                                  nq=partial(confidence._name_quality, tiers=rules.containment_tiers))


def _headers(summary: Summary, a: str, b: str):
    for plan in summary.plans.values():
        ha, hb = plan.headers.get((a, 0)), plan.headers.get((b, 0))
        if ha is not None and hb is not None:
            return ha, hb
    return None


def _outcome(summary: Summary, mid: str) -> str | None:
    for plan in summary.plans.values():
        if mid in plan.outcomes:
            return plan.outcomes[mid]
    return None


def _status(summary: Summary, pair) -> dict:
    hit = summary.pairs.get(pair)
    if hit is not None:
        return {"class": hit[0], "score": hit[1], "why": None}
    a, b = pair
    if not summary.params["diagnostic"]:
        return {"class": None, "score": None, "why": "neoverení kandidáti sú v profile vypnutí"}
    for plan in summary.plans.values():
        for _ids, gpairs in plan.groups:
            for p in gpairs:
                if {p.a, p.b} == {a, b}:
                    return {"class": None, "score": p.score,
                            "why": f"istota {p.score} % je pod prahom profilu {summary.params['min_confidence']} %"}
    why = [f"{m}: {_outcome(summary, m)}" for m in pair if _outcome(summary, m)]
    vetoes = sorted({r for m in pair for r, outcome, _ in summary.decisions.get(m, ()) if outcome == "distinct"})
    if vetoes:
        why.append("rozsudok overenej cesty: " + ", ".join(vetoes))
    return {"class": None, "score": None, "why": "; ".join(why) or "pár neprešiel posúdením hlavičiek"}


def explain_pair(pair, sa: Summary, sb: Summary) -> dict:
    """Ktoré pravidlá spôsobili rozdielny výsledok páru (kontrafaktuálne: jeden parameter A nahradený B)."""
    pa, pb = sa.params, sb.params
    st_a, st_b = _status(sa, pair), _status(sb, pair)
    causes = []
    # overená vrstva: rovnaká kotva = v jednej dráhe „neoverené mená“, v druhej rozpor („iný zápas“, blokuje člena)
    reasons = {lane: {r for m in pair for r, _, _ in s.decisions.get(m, ())} for lane, s in (("A", sa), ("B", sb))}
    if pa["spelling_tolerance"] != pb["spelling_tolerance"] and reasons["A"] != reasons["B"] and (
            "identity_anchor_conflict" in reasons["A"] | reasons["B"]):
        causes.append("spelling_tolerance")
    if pa["diagnostic"] != pb["diagnostic"] and None in (st_a["class"], st_b["class"]):
        causes.append("diagnostic")
    heads = _headers(sa, *pair) or _headers(sb, *pair)
    if heads is not None and pa["diagnostic"] and pb["diagnostic"]:
        ha, hb = heads
        live = ha.evidence.instance[1]
        witness_only = live and (ha.score is None or hb.score is None)
        ra, rb = confidence.Rules.from_params(pa), confidence.Rules.from_params(pb)
        ca = _assess_class(_plain_assessment(ha, hb, witness_only, ra))
        cb = _assess_class(_plain_assessment(ha, hb, witness_only, rb))
        if ca[0] != cb[0] or ca[1:2] != cb[1:2]:
            for name in ASSESSMENT_PARAMS:
                if pa[name] != pb[name]:
                    flipped = replace(ra, **{name: pb[name]})
                    if _assess_class(_plain_assessment(ha, hb, witness_only, flipped)) != ca:
                        causes.append(name)
        elif ca[0] == "pair" and pa["min_confidence"] != pb["min_confidence"] and \
                min(pa["min_confidence"], pb["min_confidence"]) <= ca[1] < max(pa["min_confidence"], pb["min_confidence"]):
            causes.append("min_confidence")
    outs = {_outcome(sa, m) for m in pair} | {_outcome(sb, m) for m in pair}
    if pa["witness_veto"] != pb["witness_veto"] and any(o and o.startswith("blocked:witness") for o in outs):
        causes.append("witness_veto")
    if not causes:
        causes.append("group" if heads is not None else "unexplained")
    return {"pair": list(pair), "A": st_a, "B": st_b, "causes": list(dict.fromkeys(causes)),
            "params": {k: [pa[k], pb[k]] for k in pa if pa[k] != pb[k]}}


def explain_sig(sig: str, sa: Summary, sb: Summary) -> dict:
    ia, ib = sa.sigs.get(sig), sb.sigs.get(sig)
    members = (ia or ib or {}).get("members") or ()
    pairs = [explain_pair(p, sa, sb) for p in combinations(sorted(members), 2)
             if (sa.pairs.get(p) is None) != (sb.pairs.get(p) is None)]
    causes = [c for p in pairs for c in p["causes"]]
    if not pairs:
        stages = {(ia or {}).get("stage"), (ib or {}).get("stage")}
        if "below_threshold" in stages:
            causes.append("min_confidence")
        elif ia and ib and ia.get("stage") != ib.get("stage"):
            causes.append("check")
        else:
            causes.append("group" if ia or ib else "unexplained")
    return {"sig": sig, "A": ia, "B": ib, "pairs": pairs, "causes": list(dict.fromkeys(causes))}


# ---------------------------------------------------------------------------------------------- štatistiky


class LaneStats:
    def __init__(self):
        self.inputs = self.errors = 0
        self.first_seq = self.last_seq = self.last_input_at = self.last_done_at = None
        self.seconds: deque = deque(maxlen=SAMPLES)
        self.cpu: deque = deque(maxlen=SAMPLES)
        self.rss_delta: deque = deque(maxlen=SAMPLES)
        self.lag: deque = deque(maxlen=SAMPLES)
        self.cpu_total = self.seconds_total = 0.0
        self.distinct, self.distinct_verified, self.distinct_diagnostic = BoundedSet(), BoundedSet(), BoundedSet()
        self.pairs_verified, self.pairs_diagnostic = BoundedSet(), BoundedSet()
        self.pairs_tracked: bool = True
        self.lifetimes: deque = deque(maxlen=LIFETIMES)
        self.closed = self.censored = 0
        self.life_total = self.life_max = 0.0
        self.rejections: Counter = Counter()
        self.invalidations: Counter = Counter()
        self.decisions: Counter = Counter()
        self.last: dict = {}
        self.labels = LabelStats()
        self.error: str | None = None

    def view(self, base_inputs: int | None, started: float, now: float) -> dict:
        life = list(self.lifetimes)
        return {
            "inputs": self.inputs, "errors": self.errors, "error": self.error,
            "coverage": round(self.inputs / base_inputs, 4) if base_inputs else None,
            "first_seq": self.first_seq, "last_seq": self.last_seq, "last_input_at": self.last_input_at,
            "last_done_at": self.last_done_at,
            "seconds": {"last": self.seconds[-1] if self.seconds else None, "p50": _pct(self.seconds, .5),
                        "p95": _pct(self.seconds, .95), "max": round(max(self.seconds), 3) if self.seconds else None},
            "cpu": {"last": self.cpu[-1] if self.cpu else None, "p50": _pct(self.cpu, .5),
                    "total": round(self.cpu_total, 2),
                    "share": round(self.cpu_total / max(1.0, now - started), 4)},
            "rss_delta_mb": {"last": self.rss_delta[-1] if self.rss_delta else None, "p95": _pct(self.rss_delta, .95)},
            "lag": {"last": self.lag[-1] if self.lag else None, "p50": _pct(self.lag, .5),
                    "max": round(max(self.lag), 3) if self.lag else None},
            "last": self.last,
            "distinct": {"all": len(self.distinct), "verified": len(self.distinct_verified),
                         "diagnostic": len(self.distinct_diagnostic),
                         "truncated": self.distinct.truncated},
            "pairs": ({"verified": len(self.pairs_verified), "diagnostic": len(self.pairs_diagnostic), "tracked": True}
                      if self.pairs_tracked else {"verified": None, "diagnostic": None, "tracked": False}),
            "lifetimes": {"closed": self.closed, "censored": self.censored,
                          "mean": round(self.life_total / self.closed, 1) if self.closed else None,
                          "p50": _pct(life, .5), "p90": _pct(life, .9), "max": round(self.life_max, 1) or None},
            "rejections": dict(self.rejections.most_common(30)),
            "invalidations": dict(self.invalidations.most_common(30)),
            "decisions": dict(self.decisions.most_common(20)),
            "labels": self.labels.view(),
        }


INVALIDATION_KEYS = (("profil", "profile_change"), ("tieň pozastavený", "shadow_paused"),
                     ("chyba výpočtu", "error"), ("kurz sa zmenil", "price_change"), ("nedostupný", "source_unavailable"),
                     ("zmizol z ponuky", "removed"), ("prešiel do LIVE", "went_live"), ("trh odstránený", "market_removed"),
                     ("trh ", "market_status"), ("výber", "selection"), ("expiroval", "expired"),
                     ("starší než limit", "too_old"), ("rodina", "family"), ("zmenili sa dôkazy", "evidence_changed"),
                     ("natívna noha", "native_leg"), ("nespĺňa", "below_min_or_rematch"))


def invalidation_kind(reason: str | None) -> str:
    text = reason or ""
    return next((kind for key, kind in INVALIDATION_KEYS if key in text), "other")


class Comparison:
    """Štatistiky aktuálneho behu porovnania (beh = pevné profily a nastavenie, kým hľadanie beží)."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self.run: dict | None = None
        self.lanes: dict[str, LaneStats] = {}
        self.summaries: dict[str, Summary] = {}
        self.common_last: tuple[Summary, Summary] | None = None
        self._reset_common()

    def _reset_common(self):
        self.common_inputs = 0
        self.seen = {"A": BoundedSet(), "B": BoundedSet()}
        self.match_seen = {"A": BoundedSet(), "B": BoundedSet()}
        self.causes: Counter = Counter()
        self.items: dict = {"opps": [], "matches": []}
        self.gaps: deque = deque(maxlen=GAPS_MAX)
        self.gaps_dropped = 0
        self.skipped: Counter = Counter()
        self.per_input: Counter = Counter()
        self.last_common_seq = None

    def begin(self, state: dict, now: float, lanes) -> dict:
        import uuid
        self.run = {"id": uuid.uuid4().hex[:12], "started": now, "ended": None, "config_revision": state["revision"],
                    "profiles": {"A": state["production"], "B": state["shadow"] if "B" in lanes else None},
                    "compare": dict(state["compare"])}
        self.lanes = {k: LaneStats() for k in lanes}
        self.summaries, self.common_last = {}, None
        self._reset_common()
        return self.run

    def end(self, now: float) -> dict | None:
        if self.run is None:
            return None
        self.run["ended"] = now
        record = self.record(now)
        self.run = None
        return record

    def _current(self, run_id) -> bool:
        """Vstup rozpracovaný cez hranicu behu (zmena profilu/parametrov počas výpočtu) sa nezapočíta nikde."""
        return self.run is not None and (run_id is None or self.run["id"] == run_id)

    def processed(self, lane: str, inp, summary: Summary, metrics: dict, active: int, counts: dict,
                  run_id: str | None = None) -> None:
        st = self.lanes.get(lane)
        if st is None or not self._current(run_id):
            return
        st.inputs += 1
        st.first_seq = inp.seq if st.first_seq is None else st.first_seq
        st.last_seq, st.last_input_at, st.last_done_at = inp.seq, inp.now, metrics["done_at"]
        st.seconds.append(round(metrics["seconds"], 3))
        st.cpu.append(round(metrics["cpu"], 3))
        st.cpu_total += metrics["cpu"]
        st.seconds_total += metrics["seconds"]
        if metrics.get("rss_delta") is not None:
            st.rss_delta.append(metrics["rss_delta"])
        st.lag.append(round(metrics["done_at"] - inp.now, 3))
        st.error = None
        for sig, info in summary.sigs.items():
            if info["stage"] == "accepted":
                st.distinct.add(sig)
                (st.distinct_verified if info["verified"] else st.distinct_diagnostic).add(sig)
            else:
                st.rejections[re.sub(r"\d+(?:[.,]\d+)?", "#", info["stage"])[:80]] += 1
        for phase, diag in (counts.get("diagnostic") or {}).items():
            for key in ("rejected", "vetoed", "blocked", "conflict", "ambiguous", "truncated"):
                if diag.get(key):
                    st.rejections[f"{phase}:{key}"] += int(diag[key])
        if summary.lightweight:
            st.pairs_tracked = False
            if summary.decision_counts:
                st.decisions.update(summary.decision_counts)
            verified_pairs = summary.verified_pairs_count or 0
            unverified_pairs = summary.unverified_pairs_count or 0
        else:
            if st.pairs_tracked:
                for pair, (cls, _score) in summary.pairs.items():
                    (st.pairs_verified if cls == "verified" else st.pairs_diagnostic).add(pair)
            for reasons in summary.decisions.values():
                for reason, outcome, _ in reasons:
                    st.decisions[f"{outcome}:{reason}"] += 1
            verified_pairs = sum(1 for c, _ in summary.pairs.values() if c == "verified")
            unverified_pairs = sum(1 for c, _ in summary.pairs.values() if c == "diagnostic")
        st.last = {"seq": inp.seq, "candidates": summary.candidates, "groups": summary.groups,
                   "verified_groups": summary.verified_groups,
                   "verified_pairs": verified_pairs,
                   "unverified_pairs": unverified_pairs,
                   "found": len(summary.sigs),
                   "accepted": sum(1 for i in summary.sigs.values() if i["stage"] == "accepted"),
                   "active": active, "seconds": round(metrics["seconds"], 3), "cpu": round(metrics["cpu"], 3),
                   "rss_mb": metrics.get("rss")}
        self.summaries[lane] = summary

    def failed(self, lane: str, error: str) -> None:
        st = self.lanes.get(lane)
        if st is not None:
            st.errors += 1
            st.error = error

    def closed(self, lane: str, opp: dict) -> None:
        st = self.lanes.get(lane)
        if st is None or opp.get("invalid_at") is None:
            return
        st.invalidations[invalidation_kind(opp.get("reason"))] += 1
        if opp.get("censored"):
            st.censored += 1
            return
        life = max(0.0, opp["invalid_at"] - opp.get("active_since", opp["first_seen"]))
        st.closed += 1
        st.life_total += life
        st.life_max = max(st.life_max, life)
        st.lifetimes.append(life)

    def gap(self, seq: int, reason: str, kind: str, now: float, run_id: str | None = None) -> None:
        if not self._current(run_id):
            return
        self.skipped[kind] += 1
        last = self.gaps[-1] if self.gaps else None
        if last is not None and last["reason"] == reason and last["to_seq"] == seq - 1:
            last.update(to_seq=seq, to_at=now, inputs=last["inputs"] + 1)
            return
        if len(self.gaps) == self.gaps.maxlen:
            self.gaps_dropped += 1
        self.gaps.append({"from_seq": seq, "to_seq": seq, "from_at": now, "to_at": now, "inputs": 1,
                          "reason": reason, "kind": kind})

    def common(self, inp, sa: Summary, sb: Summary, run_id: str | None = None) -> None:
        """Porovnanie na vstupe, ktorý spracovali obe dráhy (rovnaké exporty, register, čas aj kontrola)."""
        if not self._current(run_id) or not {"A", "B"} <= self.lanes.keys():
            return
        self.common_inputs += 1
        self.last_common_seq = inp.seq
        self.common_last = (sa, sb)
        acc_a = {s for s, i in sa.sigs.items() if i["stage"] == "accepted"}
        acc_b = {s for s, i in sb.sigs.items() if i["stage"] == "accepted"}
        self.seen["A"].update(acc_a)
        self.seen["B"].update(acc_b)
        self.match_seen["A"].update(sa.pairs)
        self.match_seen["B"].update(sb.pairs)
        for kind, a, b in (("opps", acc_a, acc_b), ("matches", sa.pairs.keys(), sb.pairs.keys())):
            self.per_input[f"{kind}:both"] += len(a & b)
            self.per_input[f"{kind}:only_a"] += len(a - b)
            self.per_input[f"{kind}:only_b"] += len(b - a)
        lab, positives = inp.labels()
        self.lanes["A"].labels.add(sa.pairs, lab, positives)
        self.lanes["B"].labels.add(sb.pairs, lab, positives)
        items = {"opps": [], "matches": []}
        # príležitosti najprv (je ich málo a sú dôležitejšie); páry len do limitu – stabilné poradie podľa crc32,
        # aby vzorka nebola posunutá abecedou stávkoviek. Súčty both/only sú vždy úplné, vysvetlenia sú vzorka.
        for kind, only_a, only_b, explain in (
                ("opps", acc_a - acc_b, acc_b - acc_a, explain_sig),
                ("matches", sa.pairs.keys() - sb.pairs.keys(), sb.pairs.keys() - sa.pairs.keys(), explain_pair)):
            budget = EXPLAIN_MAX
            for side, keys in (("A", only_a), ("B", only_b)):
                for key in sorted(keys, key=lambda k: zlib.crc32(repr(k).encode())):
                    if budget <= 0:
                        self.causes[f"{kind}:limit"] += 1
                        continue
                    budget -= 1
                    info = explain(key, sa, sb)
                    for cause in info["causes"]:
                        self.causes[f"{kind}:{cause}"] += 1
                    if len(items[kind]) < ITEMS_MAX:
                        items[kind].append({"only": side, **info})
        self.items = items

    def compare_view(self) -> dict:
        def split(seen):
            a, b = seen["A"].items, seen["B"].items
            return {"both": len(a & b), "only_a": len(a - b), "only_b": len(b - a),
                    "truncated": seen["A"].truncated or seen["B"].truncated}
        causes = {}
        for key, n in self.causes.items():
            kind, _, cause = key.partition(":")
            causes.setdefault(kind, {})[cause] = n
        n = self.common_inputs or 1
        per_input = {kind: {k: round(self.per_input[f"{kind}:{k}"] / n, 1) for k in ("both", "only_a", "only_b")}
                     for kind in ("opps", "matches")}
        # opportunities/matches = rozlíšené za celý beh (zjednotenie); per_input = priemer na spoločný vstup
        return {"common_inputs": self.common_inputs, "last_common_seq": self.last_common_seq,
                "opportunities": split(self.seen), "matches": split(self.match_seen), "per_input": per_input,
                "causes": causes, "cause_labels": CAUSE_LABELS, "gaps": list(self.gaps),
                "gaps_dropped": self.gaps_dropped, "skipped": dict(self.skipped)}

    def record(self, now: float) -> dict | None:
        if self.run is None:
            return None
        base = self.lanes["A"].inputs if "A" in self.lanes else None
        return {**self.run, "updated": now,
                "lanes": {k: st.view(base, self.run["started"], now) for k, st in self.lanes.items()},
                "comparison": self.compare_view() if "B" in self.lanes else None}

    def view(self, now: float) -> dict | None:
        rec = self.record(now)
        if rec is not None and rec["comparison"] is not None:
            rec["comparison"]["items"] = self.items
        return rec

    def explain(self, kind: str, key) -> dict | None:
        if self.common_last is None:
            return None
        sa, sb = self.common_last
        out = explain_pair(tuple(sorted(key)), sa, sb) if kind == "match" else explain_sig(key, sa, sb)
        return {"seq": sa.seq, **out}


# ---------------------------------------------------------------------------------------------- stráž zdrojov


class ShadowGuard:
    """Kedy smie bežať tieňová dráha B. Prahy sú prísnejšie ako STOP prevádzkového zberu (collection_guard):
    tieň sa zastaví skôr, než by tlak ohrozil zber alebo produkčný výpočet. Chýbajúca metrika = pauza, nie nula.
    Obnova len po RESUME_HOLD_SEC súvislého pokoja; rozpočet CPU tieňa = podiel jedného jadra v okne."""

    # Tieňová dráha si drží svoj pôvodný rozpočet aj po zmene prevádzkového STOP.
    PAUSE_CPU_PSI = 10.0
    PAUSE_MEM_PSI = 0.5
    PAUSE_AVAIL_GIB = 14
    RESUME_CPU_PSI = 5.0
    RESUME_MEM_PSI = 0.1
    RESUME_AVAIL_GIB = 15
    RESUME_HOLD_SEC = 60.0
    MAX_LAG_SEC = 60.0              # oneskorenie produkčnej dráhy A od snímky po výsledok
    MAX_RSS_MB = 3072.0             # pamäť procesu Inspectora
    WINDOW_SEC = 300.0

    def __init__(self, sampler=None, rss=None, clock=time.time):
        self._sample = sampler or collection_guard.read_sample
        self._rss = rss or current_rss_mb
        self._clock = clock
        self.paused: str | None = None
        self.paused_at: float | None = None
        self._calm_since: float | None = None
        self._swap: int | None = None
        self._runs: deque = deque()
        self.last: dict | None = None
        self.pauses = self.resumes = 0

    def note_run(self, now: float, cpu: float) -> None:
        self._runs.append((now, cpu))
        while self._runs and self._runs[0][0] < now - self.WINDOW_SEC:
            self._runs.popleft()

    def share(self, now: float, since: float) -> float:
        window = min(self.WINDOW_SEC, max(1.0, now - since))
        return sum(cpu for t, cpu in self._runs if t >= now - window) / window

    def _pause(self, now: float, reason: str) -> tuple[bool, str, str]:
        if self.paused is None:
            self.pauses += 1
            self.paused_at = now
        self.paused, self._calm_since = reason, None
        return False, reason, "pause"

    def decide(self, now: float, lag_a: float | None, max_share: float, since: float) -> tuple[bool, str | None, str | None]:
        try:
            s = self._sample()
            rss = self._rss()
        except (OSError, ValueError) as e:
            self.last = None
            return self._pause(now, f"metriky hostiteľa nedostupné ({e})")
        moved = self._swap is not None and s.swap_out != self._swap
        self._swap = s.swap_out
        self.last = {"at": now, "available_gib": round(s.available_kib / 1024**2, 2), "cpu_psi": s.cpu_some_10,
                     "memory_psi": s.memory_some_10, "swap_out": s.swap_out, "rss_mb": rss, "lag_a": lag_a}
        if rss is None:
            return self._pause(now, "pamäť procesu sa nedá zmerať")
        pressure = (f"MemAvailable {s.available_kib / 1024**2:.1f} GiB < {self.PAUSE_AVAIL_GIB} GiB"
                    if s.available_kib < self.PAUSE_AVAIL_GIB * 1024**2 else
                    f"CPU PSI {s.cpu_some_10:g} % ≥ {self.PAUSE_CPU_PSI:g} %" if s.cpu_some_10 >= self.PAUSE_CPU_PSI else
                    f"pamäťový PSI {s.memory_some_10:g} % ≥ {self.PAUSE_MEM_PSI:g} %"
                    if s.memory_some_10 >= self.PAUSE_MEM_PSI else
                    "swap-out od poslednej vzorky" if moved else
                    f"pamäť Inspectora {rss:.0f} MB > {self.MAX_RSS_MB:.0f} MB" if rss > self.MAX_RSS_MB else
                    f"produkčná dráha A mešká {lag_a:.0f} s" if lag_a is not None and lag_a > self.MAX_LAG_SEC else None)
        if pressure:
            return self._pause(now, pressure)
        if self.paused is not None:
            calm = (s.cpu_some_10 < self.RESUME_CPU_PSI and s.memory_some_10 < self.RESUME_MEM_PSI
                    and s.available_kib >= self.RESUME_AVAIL_GIB * 1024**2)
            if not calm:
                self._calm_since = None
                return False, f"čaká na pokles tlaku ({self.paused})", "pause"
            self._calm_since = self._calm_since if self._calm_since is not None else now
            if now - self._calm_since < self.RESUME_HOLD_SEC:
                return False, f"obnova po {self.RESUME_HOLD_SEC:.0f} s pokoja ({self.paused})", "pause"
            self.paused = self.paused_at = self._calm_since = None
            self.resumes += 1
        share = self.share(now, since)
        if share > max_share:
            return False, f"rozpočet CPU tieňa {share:.0%} > {max_share:.0%} jadra", "budget"
        return True, None, None

    def view(self) -> dict:
        return {"paused": self.paused, "paused_at": self.paused_at, "pauses": self.pauses, "resumes": self.resumes,
                "last": self.last, "thresholds": {
                    "pause": {"cpu_psi": self.PAUSE_CPU_PSI, "memory_psi": self.PAUSE_MEM_PSI,
                              "available_gib": self.PAUSE_AVAIL_GIB, "rss_mb": self.MAX_RSS_MB,
                              "lag_a_sec": self.MAX_LAG_SEC, "swap_out": "žiadny nový"},
                    "resume": {"cpu_psi": self.RESUME_CPU_PSI, "memory_psi": self.RESUME_MEM_PSI,
                               "available_gib": self.RESUME_AVAIL_GIB, "hold_sec": self.RESUME_HOLD_SEC},
                    "collection_guard_stop": {"cpu_psi": collection_guard.MAX_CPU_PSI,
                                              "cpu_samples": collection_guard.CPU_PSI_SAMPLES,
                                              "cpu_severe_psi": collection_guard.SEVERE_CPU_PSI,
                                              "memory_psi": collection_guard.MAX_MEMORY_PSI,
                                              "memory_samples": collection_guard.MEMORY_PSI_SAMPLES,
                                              "memory_severe_psi": collection_guard.SEVERE_MEMORY_PSI,
                                              "sample_interval_sec": collection_guard.SAMPLE_INTERVAL_SEC,
                                              "available_gib": collection_guard.MIN_AVAILABLE_GIB}}}


def profile_label(profile: dict | None) -> dict | None:
    if profile is None:
        return None
    return {"name": profile["name"], "version": profile["version"], "digest": profile["digest"],
            "verified_digest": profile["verified_digest"], "preset": profile.get("preset")}

