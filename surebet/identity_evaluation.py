"""Nezávislé vyhodnotenie overenej identity: korpus, produkčný incident, holdout a príležitosti.

Nezávislosť:
- Pravda je mapa natívne ID -> ručne označená inštancia zápasu (`instance`) a zoznam
  očakávaných skupín, nie výstup resolvera. `expect_groups` je kurátorský zámer, nie orákulum;
  skóre sa počíta z `instance` dvojíc, takže úprava očakávaní nemôže skryť stratu dvojice.
- Zamrznutá kópia 30-prípadového korpusu (`baseline_corpus_20261129.json`) fixuje labely
  základnej revízie 2f2015ac; živý test sa čítа len na porovnanie driftu.
- Holdout (`holdout_20261129.json`) je nový a nezávislý od resolvera, bootstrapu aj návrhov.
- Produkčný incident používa samostatný orákulum (`incident_oracle.json`) zo správy o incidente,
  nie rozhodnutia resolvera; vstupné telá sú bajtová kópia zachovaného dôkazu.

Metriky: TP/FP/FN na dvojiciach, precision/recall, oddelene abstencie (dôvod každej
nepotvrdenej pravej dvojice), legacy baseline (`merge_sources`) vs kandidát
(`resolve_verified`). Príležitosti sa označujú podľa natívnych ID nôh; bez úplného
pôvodu alebo bez známej inštancie sa neoznačujú (žiadne vymyslené labely).

  python -m surebet.identity_evaluation [--json CESTA]
  python -m surebet.identity_evaluation_tests [--strict]
"""
from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import datetime, timezone
from itertools import combinations, permutations, product
from pathlib import Path

from . import arbitrage, identity, matcher, publication
from .ingestion import bridge
from .ingestion.contract import (Batch, Fixture, Health, Market, Selection, Semantics, SNAPSHOT,
                                 OPEN, REGULATION, WINNER, from_json)
from .ingestion.store import APPLIED, OddsStore
from .match_store import MatchStore, evidence_snapshot
from .models import Event, Quote

FIXTURES = Path(__file__).with_name("fixtures") / "identity_evaluation"
BASELINE = FIXTURES / "baseline_corpus_20261129.json"
HOLDOUT = FIXTURES / "holdout_20261129.json"
INCIDENT_ORACLE = FIXTURES / "incident_oracle.json"
INCIDENT_REPLAY = Path(__file__).with_name("fixtures") / "verified_identity" / "incident_20261128_replay.json"
INCIDENT_SHA256 = "3ec1dc47e2e07156d4acc4afd718a6a2ab392ffc90197ae256b70d41f44a4db7"

BASELINE_NOW = 1795878600.0          # rovnaký zamrznutý čas ako pôvodná regresia
HOLDOUT_NOW = 1795877400.0           # pred štartom všetkých holdout zápasov
OPPORTUNITY_MAX_AGE = 600.0


# --------------------------------------------------------------------------- dáta

def _exact(name: str) -> str:
    return identity.exact_name(name)


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _keys(native: dict) -> tuple[str, str]:
    sides = native.get("side_keys")
    return tuple(sides) if sides else (_exact(native["home"]), _exact(native["away"]))


def event_of(native: dict, now: float) -> Event:
    """Natívny zápas z JSON: hlavička, zdroj a presné natívne ID trhu/výberu v `trace`."""
    start = native.get("start")
    source = native.get("source", "prematch")
    book = native["book"]
    ev = Event(
        id=f"{book}:{native['fixture']}", sport=native.get("sport", "soccer"),
        league=native.get("league", ""), home=native["home"], away=native["away"],
        start=datetime.fromtimestamp(start, tz=timezone.utc) if start is not None else None,
        live=bool(native.get("live", False)), competition_id=native.get("competition_id", ""),
        start_real=start is not None, refs=dict(native.get("refs", {})), score=native.get("score"),
        identity_source=(book, source) if source is not None else None)
    for quote in native.get("quotes", ()):
        if isinstance(quote, dict):
            market, outcome, role, price = quote["market"], quote["outcome"], quote.get("role"), quote["price"]
            market_id = quote.get("market_id") or market
            selection_id = quote.get("selection_id") or outcome
        else:
            market, outcome, role, price = quote
            market_id, selection_id = market, outcome
        ev.add_quote(market, outcome, Quote(
            book, price, ref=native["fixture"], updated=now - 5, expires=now + OPPORTUNITY_MAX_AGE,
            trace=None if source is None else f"{source}|{market_id}|{selection_id}"))
    return ev


def _pairs(ids) -> frozenset[tuple[str, str]]:
    return frozenset(combinations(sorted(set(ids)), 2))


def _group_pairs(groups) -> frozenset[tuple[str, str]]:
    return frozenset(pair for group in groups for pair in _pairs(group))


def _truth(natives) -> dict[str, tuple[str, ...]]:
    groups: dict[str, list[str]] = {}
    for n in natives:
        instance = n.get("instance")
        if instance:
            groups.setdefault(instance, []).append(f"{n['book']}:{n['fixture']}")
    return {instance: tuple(sorted(ids)) for instance, ids in groups.items()}


def _truth_pairs(natives) -> frozenset[tuple[str, str]]:
    return frozenset(p for ids in _truth(natives).values() for p in _pairs(ids))


def _orientation(natives, group) -> dict[str, str]:
    by_id = {f"{n['book']}:{n['fixture']}": n for n in natives}
    founder = by_id[min(group)]
    hf, af = _keys(founder)
    out = {}
    for mid in group:
        h, a = _keys(by_id[mid])
        out[mid] = "same" if (h, a) == (hf, af) else "swapped" if (h, a) == (af, hf) else "unknown"
    return out


def _normalize_case(case: dict) -> dict:
    if "expect" in case:
        return case
    return {"name": case["name"], "natives": case["natives"], "bindings": case.get("bindings", ()),
            "denied": case.get("denied", ()),
            "expect": {"groups": [list(group) for group in case.get("expect_groups", ())],
                       "abstain": None, "ambiguous": bool(case.get("expect_ambiguous"))}}


# --------------------------------------------------------------------------- register

def _registry(path: Path, bindings, denied) -> MatchStore:
    store = MatchStore(path=str(path))
    for b in bindings:
        store.record_verified_binding(
            b["kind"], b["book"], b.get("source", "prematch"), b.get("sport", "soccer"),
            b["native"], b["canonical"],
            provenance=b.get("provenance", "test: identity_evaluation fixture"),
            author="identity_evaluation", confidence=1.0, valid_until=b.get("valid_until"))
    for key in denied or ():
        store.add_override("pair", key, "different", author="identity_evaluation", reason="gold negative")
    return store


def ingestion_store(case: dict, now: float, *, flip=(), store=None, seq: int = 1) -> OddsStore:
    """Skutočný ingestion Store z JSON holdout zápasov (h2h).

    Používa sa na `publication.validate_current` s autoritatívnou kópiou zdroja a tokenom
    spojitosti; `flip`/`seq` simulujú neskoršiu dávku (aktualizácia toho istého zdroja).
    """
    store = store or OddsStore(clock=lambda: now, identity_index=True)
    for n in case["natives"]:
        home, away = (n["away"], n["home"]) if n["book"] in flip else (n["home"], n["away"])
        markets = {}
        for quote in n.get("quotes", ()):
            assert quote["market"] == "h2h", quote["market"]
            markets.setdefault(quote["market_id"], []).append(quote)
        built = []
        for market_id, quotes in markets.items():
            selections = tuple(Selection(q["selection_id"], q["outcome"], q["price"], role=q["role"])
                               for q in quotes)
            built.append(Market(market_id, "h2h", selections, type_id="h2h",
                                semantics=Semantics(WINNER, 3, scope=REGULATION),
                                confirmed_at=now - 5, max_age=OPPORTUNITY_MAX_AGE, observed_at=now - 5,
                                transport="rest"))
        fixture = Fixture(
            id=n["fixture"], name=f"{home} - {away}", sport_raw="eval", confirmed_at=now - 5,
            max_age=OPPORTUNITY_MAX_AGE, markets=tuple(built), sport=n.get("sport", "soccer"),
            competition=n.get("league", ""), competition_id=n.get("competition_id") or None,
            home=home, away=away, start=n["start"], live=bool(n.get("live")), status=OPEN,
            complete=True, declared_markets=len(built), observed_at=now - 5)
        assert store.apply(Batch(n["book"], n.get("source", "prematch"), "identity-eval", seq,
                                 SNAPSHOT, now, Health(True, "connected", ttl=OPPORTUNITY_MAX_AGE),
                                 fixtures=(fixture,))).status == APPLIED
    return store


def ingestion_sources(store: OddsStore, books, now: float) -> list[list[Event]]:
    """Export z ingestion Store rovnako ako produkcia (natívne ID trhov/výberov v `trace`)."""
    sources = []
    for book in books:
        events, report = bridge.export(store, book, False, now)
        assert report.fixtures and report.events, (book, report.as_dict())
        sources.append(events)
    return sources


# --------------------------------------------------------------------------- diagnostika

def _gap(ev: Event, snap) -> str:
    """Prečo `fixture_evidence` pre tento zápas chýba (diagnostika, nie pravda)."""
    if not snap.available:
        return "registry_unavailable"
    scope = ev.identity_source
    if not scope or not all(scope):
        return "missing_identity_source"
    book, source = scope
    if ev.identity_conflict:
        return "identity_conflict"
    if not ev.id.startswith(book + ":"):
        return "identity_scope_mismatch"
    if not ev.sport:
        return "missing_sport"
    if not ev.start_real or ev.start is None or ev.start.utcoffset() is None:
        return "missing_or_naive_start"
    sig = identity.fixture_evidence(ev, snap)
    if sig is not None:
        return "ok"
    checks = []
    for name in (ev.home, ev.away):
        if "/" in name:
            checks.extend(identity.split_doubles(name))
        else:
            checks.append(name)
    checks.append(ev.competition_id or "name:" + _exact(ev.league))
    for kind, native in (("participant", _exact(x)) for x in checks[:-1]):
        record = snap.lookup(kind, book, source, ev.sport, native)
        if record is not None and not record.active:
            return "binding_revoked_or_expired"
    record = snap.lookup("competition", book, source, ev.sport, checks[-1])
    if record is not None and not record.active:
        return "binding_revoked_or_expired"
    return "participants_or_evidence_rejected"


def _reason(pair, by_id, sigs, decisions, snap) -> dict:
    for d in decisions:
        if set(pair) <= set(d.get("members", ())):
            return {"outcome": d.get("outcome", "?"), "reason": ",".join(d.get("reasons") or ())}
    a, b = pair
    ga, gb = _gap(by_id[a], snap), _gap(by_id[b], snap)
    if ga != "ok" or gb != "ok":
        return {"outcome": "no_evidence", "reason": f"{a}={ga};{b}={gb}"}
    sa, sb = sigs[a], sigs[b]
    if sa.instance != sb.instance:
        return {"outcome": "no_confirm", "reason": "different_instance"}
    if not (sa.contexts & sb.contexts):
        return {"outcome": "no_confirm", "reason": "no_common_context"}
    if not matcher._cohort_evidence([(by_id[a], sa), (by_id[b], sb)]):
        return {"outcome": "no_confirm", "reason": "incompatible_claims"}
    return {"outcome": "no_confirm", "reason": "not_candidate"}


# --------------------------------------------------------------------------- príležitosti

def opportunity_facts(events, oracle_instances: dict[str, str], now: float, *, native_ids: bool,
                      evidence=None) -> list[dict]:
    """Príležitosti rozdelené: matematický kandidát, identitou pokrytý, skutočne publikovateľný.

    `snapshot_valid` je offline brána `publication.validate` so zamrznutou snímkou; nevytvára
    tvrdenie o aktuálnom stave zdroja, trhu ani odoslaní. Aktuálny stav overuje až
    `publication.validate_current` v teste (`current_identity_verified`). Natívne ID
    trhu/výberu a orientácia nôh sú diagnostika.
    """
    facts = []
    for sb in arbitrage.find_surebets(events, total_stake=100.0, min_profit=1.0,
                                      max_age_sec=OPPORTUNITY_MAX_AGE, round_to=1.0, now=now):
        legs = []
        for leg in sb.legs:
            native = publication.native_fields(leg)
            key = f"{leg.bookmaker}:{native['fixture']}" if native else None
            complete = bool(native) and (not native_ids or bool(
                native.get("market_id") and native.get("selection_id")))
            legs.append({"bookmaker": leg.bookmaker, "outcome": leg.outcome, "price": leg.price,
                         "fixture": native.get("fixture") if native else None,
                         "market_id": native.get("market_id") if native else None,
                         "selection_id": native.get("selection_id") if native else None,
                         "instance": oracle_instances.get(key) if key else None,
                         "complete": complete})
        instances = {leg["instance"] for leg in legs if leg["instance"]}
        unlabelled = any(not leg["complete"] or not leg["instance"] for leg in legs)
        cross = not unlabelled and len(instances) > 1
        reason = "no_evidence"
        if evidence is not None:
            reason = publication.validate(sb, evidence, now, OPPORTUNITY_MAX_AGE)
        facts.append({"market": sb.market, "profit_pct": sb.profit_pct, "legs": legs,
                      "unlabelled": unlabelled, "cross_instance": cross,
                      "identity_valid": not unlabelled and not cross,
                      "publish_reason": reason, "snapshot_valid": reason is None})
    return facts


def legs_match(legs, expected) -> bool:
    """Presná zhoda (stávkovka, natívny zápas, trh, výber, outcome v zlúčenej orientácii)."""
    got = sorted((leg["bookmaker"], leg["fixture"], leg["market_id"], leg["selection_id"],
                  leg["outcome"]) for leg in legs)
    want = sorted((e["book"], e["fixture"], e["market_id"], e["selection_id"], e["outcome"])
                  for e in expected)
    return got == want


# --------------------------------------------------------------------------- jeden prípad

def evaluate_case(case: dict, now: float) -> dict:
    """Spustí obe cesty na tom istom vstupe a zmeria ich proti ručným labelom."""
    natives = case["natives"]
    ids = [f"{n['book']}:{n['fixture']}" for n in natives]
    by_id = {f"{n['book']}:{n['fixture']}": event_of(n, now) for n in natives}
    sources: dict[str, list[Event]] = {}
    for n in natives:
        sources.setdefault(n["book"], []).append(by_id[f"{n['book']}:{n['fixture']}"])
    ordered = list(sources.values())
    oracle = {f"{n['book']}:{n['fixture']}": n.get("instance") for n in natives if n.get("instance")}

    with tempfile.TemporaryDirectory(prefix="identity-eval-") as td:
        registry = Path(td) / "registry.sqlite3"
        store = _registry(registry, case.get("bindings", ()), case.get("denied", ()))
        try:
            snap = evidence_snapshot(path=registry, now=now)
            before = len(snap.records)
            proposals = []
            res = matcher.resolve_verified(ordered, evidence=snap,
                                           propose=lambda **kw: proposals.append(kw))
            after = len(evidence_snapshot(path=registry, now=now).records)
        finally:
            store.close()

    groups = {ev.canonical_id: tuple(sorted(ev.members)) for ev in res.confirmed if len(ev.members) > 1}
    predicted = _group_pairs(groups.values())
    truth = _truth_pairs(natives)
    expected = _group_pairs(case["expect"].get("groups", ()))

    orientation_errors = []
    for ev in res.confirmed:
        if len(ev.members) < 2:
            if ev.orient != {ev.members[0]: "same"}:
                orientation_errors.append({"group": tuple(ev.members), "got": dict(ev.orient)})
            continue
        want = _orientation(natives, tuple(ev.members))
        got = {mid: ev.orient.get(mid) for mid in ev.members}
        if got != want:
            orientation_errors.append({"group": tuple(ev.members), "want": want, "got": got})

    sigs = {mid: identity.fixture_evidence(ev, snap) for mid, ev in by_id.items()}
    abstentions = []
    for pair in sorted(truth - predicted):
        reason = _reason(pair, by_id, sigs, res.decisions, snap)
        abstentions.append({"pair": pair, **reason})
    signature_gaps = [{"id": mid, "gap": _gap(ev, snap)} for mid, ev in sorted(by_id.items())
                      if _gap(ev, snap) != "ok"]
    anchored = any(b.get("kind") == "external" for b in case.get("bindings", ())) \
        and any(n.get("refs") for n in natives)

    facts = opportunity_facts(res.confirmed, oracle, now,
                              native_ids=bool(case.get("opportunity_native_ids")), evidence=snap)
    expected_legs = case["expect"].get("opportunity_legs")
    for fact in facts:
        fact["legs_expected"] = legs_match(fact["legs"], expected_legs) if expected_legs else None
    legacy = _legacy(ordered, truth)

    tp = len(predicted & truth)
    fp = len(predicted - truth)
    fn = len(truth - predicted)
    etp = len(predicted & expected)
    efn = len(expected - predicted)
    return {
        "name": case["name"], "ids": ids, "groups": groups, "predicted_pairs": predicted,
        "truth_pairs": truth, "expected_pairs": expected,
        "tp": tp, "fp": fp, "fn": fn, "expected_tp": etp, "expected_fn": efn,
        "precision": (tp / (tp + fp)) if (tp + fp) else None,
        "recall": (tp / (tp + fn)) if (tp + fn) else None,
        "expected_recall": (etp / (etp + efn)) if (etp + efn) else None,
        "abstentions": abstentions,
        "ambiguous": sum(1 for d in res.decisions if d.get("outcome") == "ambiguous"),
        "distinct": sum(1 for d in res.decisions if d.get("outcome") == "distinct"),
        "provisional": len(res.provisional),
        "orientation_errors": orientation_errors,
        "signature_gaps": signature_gaps,
        "coverage_complete": sorted(m for ev in res.confirmed for m in ev.members) == sorted(ids),
        "proposals": proposals, "registry_unchanged": before == after,
        "anchored": anchored,
        "opportunities": facts,
        "legacy": legacy,
        "_resolution": res, "_evidence": snap,
    }


def _legacy(sources, truth) -> dict:
    if any(ev.start is None for src in sources for ev in src):
        return {"tp": None, "fp": None, "fn": None, "groups": {}}
    merged = matcher.merge_sources(sources)
    groups = {ev.canonical_id: tuple(sorted(ev.members)) for ev in merged if len(ev.members) > 1}
    predicted = _group_pairs(groups.values())
    return {"tp": len(predicted & truth), "fp": len(predicted - truth), "fn": len(truth - predicted),
            "groups": groups}


# --------------------------------------------------------------------------- korpusy

def baseline_cases() -> list[dict]:
    return [_normalize_case(c) for c in _load(BASELINE)["cases"]]


def holdout_cases() -> list[dict]:
    return [_normalize_case(c) for c in _load(HOLDOUT)["cases"]]


def evaluate_baseline() -> list[dict]:
    return [evaluate_case(case, BASELINE_NOW) for case in baseline_cases()]


def evaluate_holdout() -> list[dict]:
    return [evaluate_case(case, HOLDOUT_NOW) for case in holdout_cases()]


def _totals(rows) -> dict:
    tp = sum(r["tp"] for r in rows)
    fp = sum(r["fp"] for r in rows)
    fn = sum(r["fn"] for r in rows)
    etp = sum(r["expected_tp"] for r in rows)
    efn = sum(r["expected_fn"] for r in rows)
    ltp = sum(r["legacy"]["tp"] or 0 for r in rows)
    lfp = sum(r["legacy"]["fp"] or 0 for r in rows)
    lfn = sum(r["legacy"]["fn"] or 0 for r in rows)
    return {
        "cases": len(rows),
        "tp": tp, "fp": fp, "fn": fn,
        "precision": (tp / (tp + fp)) if (tp + fp) else None,
        "recall": (tp / (tp + fn)) if (tp + fn) else None,
        "expected_tp": etp, "expected_fn": efn,
        "expected_recall": (etp / (etp + efn)) if (etp + efn) else None,
        "abstentions": sum(len(r["abstentions"]) for r in rows),
        "legacy": {"tp": ltp, "fp": lfp, "fn": lfn,
                   "precision": (ltp / (ltp + lfp)) if (ltp + lfp) else None,
                   "recall": (ltp / (ltp + lfn)) if (ltp + lfn) else None},
        "ambiguous": sum(r["ambiguous"] for r in rows),
        "distinct": sum(r["distinct"] for r in rows),
        "provisional": sum(r["provisional"] for r in rows),
        "orientation_errors": sum(len(r["orientation_errors"]) for r in rows),
        "incomplete_coverage": sum(1 for r in rows if not r["coverage_complete"]),
        "signature_gaps": sum(len(r["signature_gaps"]) for r in rows),
    }


def aggregate(rows) -> dict:
    """Celkovo + oddelene anchored (externá kotva vo dôkaze) a independent (len labely)."""
    summary = _totals(rows)
    summary["anchored"] = _totals([r for r in rows if r["anchored"]])
    summary["independent"] = _totals([r for r in rows if not r["anchored"]])
    return summary


# --------------------------------------------------------------------------- produkčný incident

def load_incident() -> tuple[dict, dict, float]:
    raw = INCIDENT_REPLAY.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == INCIDENT_SHA256, "incident fixture sa zmenil"
    data = json.loads(raw)
    batches = {b["bookmaker"]: b for b in data["batches"]}
    oracle = _load(INCIDENT_ORACLE)
    assert set(batches) == {"FortunaSK", "NikeSK"}
    for book, batch in batches.items():
        assert {f["id"] for f in batch["fixtures"]} == \
               {f["fixture"] for f in oracle["fixtures"] if f["book"] == book}, book
        for fx in batch["fixtures"]:
            label = next(f for f in oracle["fixtures"] if f["book"] == book and f["fixture"] == fx["id"])
            assert (fx["home"], fx["away"]) == (label["home"], label["away"]), "fixture sa nezhoduje"
            assert identity.exact_name(fx["home"]) == label["sides"][0]
            assert identity.exact_name(fx["away"]) == label["sides"][1]
    return batches, oracle, float(data["at"])


def _incident_evidence(oracle) -> list[dict]:
    evidence = [dict(b, provenance="incident report: manual native-id label") for b in oracle["evidence"]]
    assert all(b["kind"] in ("participant", "competition") for b in evidence), \
        "incident oracle nesmie stáť na externej kotve"
    return evidence


def run_incident() -> dict:
    """Všetky poradia kníh a zápasov; jedna snímka, dve cesty, príležitosti podľa natívnych ID."""
    batches, oracle, now = load_incident()
    instances = {f"{f['book']}:{f['fixture']}": f["instance"] for f in oracle["fixtures"]}
    truth = _group_pairs(_truth(oracle["fixtures"]).values())
    variants = []
    for book_order in permutations(("FortunaSK", "NikeSK")):
        for flips in product((False, True), repeat=2):
            reverse = dict(zip(("FortunaSK", "NikeSK"), flips))
            with tempfile.TemporaryDirectory(prefix="identity-incident-") as td:
                store = OddsStore(clock=lambda: now)
                for book in book_order:
                    assert not store.apply(from_json(batches[book])).resync
                by_book = {}
                for book in ("FortunaSK", "NikeSK"):
                    events, report = bridge.export(store, book, False, now)
                    assert report.fixtures and report.events
                    by_book[book] = list(reversed(events)) if reverse[book] else list(events)
                sources = [by_book[book] for book in book_order]
                reg_path = Path(td) / "registry.sqlite3"
                reg = _registry(reg_path, _incident_evidence(oracle), ())
                try:
                    snap = evidence_snapshot(path=reg_path, now=now)
                    res = matcher.resolve_verified(sources, evidence=snap)
                finally:
                    reg.close()
                groups = {ev.canonical_id: tuple(sorted(ev.members)) for ev in res.confirmed
                          if len(ev.members) > 1}
                predicted = _group_pairs(groups.values())
                orientation = {mid: ev.orient.get(mid) for ev in res.confirmed for mid in ev.members}
                verified = all(matcher.verify_event_group(ev, snap) for ev in res.confirmed
                               if len(ev.members) > 1)
                candidate_facts = opportunity_facts(res.confirmed, instances, now, native_ids=True,
                                                    evidence=snap)
                legacy = matcher.merge_sources(sources)
                legacy_facts = opportunity_facts(legacy, instances, now, native_ids=True,
                                                 evidence=snap)
                variants.append({
                    "order": book_order, "reverse": dict(reverse),
                    "groups": groups,
                    "tp": len(predicted & truth), "fp": len(predicted - truth),
                    "fn": len(truth - predicted),
                    "singles": sum(1 for ev in res.confirmed if len(ev.members) == 1),
                    "orientation": orientation,
                    "verified": verified,
                    "ambiguous": sum(1 for d in res.decisions if d.get("outcome") == "ambiguous"),
                    "candidate_opportunities": candidate_facts,
                    "legacy_opportunities": legacy_facts,
                })
    return {"now": now, "variants": variants, "truth_pairs": truth,
            "oracle_instances": instances, "anchor_evidence": False,
            "candidate": _opportunity_totals(variants, "candidate_opportunities"),
            "legacy": _opportunity_totals(variants, "legacy_opportunities")}


def _opportunity_totals(variants, key) -> dict:
    snapshot_valid = cross = unlabelled = tips = 0
    for variant in variants:
        for fact in variant[key]:
            tips += 1
            snapshot_valid += fact["snapshot_valid"]
            cross += fact["cross_instance"]
            unlabelled += fact["unlabelled"]
    return {"tips": tips, "snapshot_valid": snapshot_valid, "cross_instance": cross,
            "unlabelled": unlabelled, "current_identity_verified": None}


# --------------------------------------------------------------------------- zmrazenie baseline

# --------------------------------------------------------------------------- report

def _fmt(value, digits=3):
    return "—" if value is None else f"{value:.{digits}f}"


def holdout_gaps(rows) -> list[dict]:
    gaps = []
    for row in rows:
        case = next(c for c in holdout_cases() if c["name"] == row["name"])
        expected = _group_pairs(case["expect"].get("groups", ()))
        got = _group_pairs(row["groups"].values())
        if got != expected:
            gaps.append({"name": row["name"], "expected": sorted(expected), "got": sorted(got),
                         "abstentions": row["abstentions"]})
    return gaps


def report(output: Path | None = None) -> dict:
    baseline_rows = evaluate_baseline()
    holdout_rows = evaluate_holdout()
    incident = run_incident()
    control = next((r for r in holdout_rows if r["opportunities"]), None)
    result = {
        "baseline": {"rows": baseline_rows, "totals": aggregate(baseline_rows)},
        "holdout": {"rows": holdout_rows, "totals": aggregate(holdout_rows),
                    "gaps": holdout_gaps(holdout_rows)},
        "incident": incident,
        "controls": {"labelled_opportunities": sum(1 for r in holdout_rows for f in r["opportunities"]
                                                   if f["snapshot_valid"] or f["cross_instance"]),
                     "snapshot_valid": (control["opportunities"][0]["snapshot_valid"]
                                        if control and control["opportunities"] else 0)},
    }
    if output is not None:
        def clean(value):
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items() if not k.startswith("_")}
            if isinstance(value, (list, tuple, set, frozenset)):
                return [clean(v) for v in value]
            return value
        output.write_text(json.dumps(clean(result), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    b = result["baseline"]["totals"]
    h = result["holdout"]["totals"]
    print(f"baseline corpus: cases={b['cases']} new[TP={b['tp']} FP={b['fp']} FN={b['fn']} "
          f"P={_fmt(b['precision'])} R={_fmt(b['recall'])} abstain={b['abstentions']} "
          f"expected={b['expected_tp']}/{b['expected_tp'] + b['expected_fn']}] "
          f"legacy[TP={b['legacy']['tp']} FP={b['legacy']['fp']} FN={b['legacy']['fn']}] "
          f"orientation_errors={b['orientation_errors']} incomplete_coverage={b['incomplete_coverage']}")
    for label in ("independent", "anchored"):
        part = b[label]
        print(f"  {label}: cases={part['cases']} TP={part['tp']} FP={part['fp']} FN={part['fn']} "
              f"P={_fmt(part['precision'])} R={_fmt(part['recall'])} "
              f"legacy[TP={part['legacy']['tp']} FP={part['legacy']['fp']} FN={part['legacy']['fn']}]")
    print(f"holdout:        cases={h['cases']} new[TP={h['tp']} FP={h['fp']} FN={h['fn']} "
          f"P={_fmt(h['precision'])} R={_fmt(h['recall'])} abstain={h['abstentions']} "
          f"expected={h['expected_tp']}/{h['expected_tp'] + h['expected_fn']}] "
          f"legacy[TP={h['legacy']['tp']} FP={h['legacy']['fp']} FN={h['legacy']['fn']}] "
          f"gaps={len(result['holdout']['gaps'])}")
    for gap in result["holdout"]["gaps"]:
        print(f"  GAP {gap['name']}: expected={gap['expected']} got={gap['got']}")
    c, l = incident["candidate"], incident["legacy"]
    print(f"incident:       variants={len(incident['variants'])} "
          f"candidate[tips={c['tips']} snapshot_valid={c['snapshot_valid']} "
          f"cross={c['cross_instance']} unlabelled={c['unlabelled']}] "
          f"legacy[tips={l['tips']} snapshot_valid={l['snapshot_valid']} "
          f"cross={l['cross_instance']} unlabelled={l['unlabelled']}]")
    return result


def main() -> None:
    import sys

    output = None
    if "--json" in sys.argv:
        output = Path(sys.argv[sys.argv.index("--json") + 1])
    report(output)


if __name__ == "__main__":
    main()
