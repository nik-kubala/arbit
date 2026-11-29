"""Nezávislé testy vyhodnotenia identity: korpus, holdout, incident, publikačná brána.

  python -m surebet.identity_evaluation_tests

Testy nesmú učiť labely resolveru: pravda je `instance` z JSON, `expect_groups` je
samostatný kurátorský zámer a `expect.abstain` je zámerné zadržanie pravej dvojice.
Skóre počíta dvojice z `instance`; negatívne kontroly dokazujú, že hodnotenie odhalí
kríženie aj úplnú abstinenciu a že `snapshot_valid`/`current_identity_verified` vznikajú len
z publikačnej brány, nie z diagnózy vlastníctva nôh.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from . import arbitrage, matcher, publication
from .identity_evaluation import (
    BASELINE, BASELINE_NOW, HOLDOUT, HOLDOUT_NOW, INCIDENT_ORACLE, OPPORTUNITY_MAX_AGE,
    _group_pairs, _registry, _truth_pairs, aggregate, baseline_cases, evaluate_baseline,
    evaluate_holdout, event_of, holdout_cases, ingestion_sources, ingestion_store,
    legs_match, run_incident)
from .match_store import evidence_snapshot

BASELINE_SOURCE_SHA256 = "dfc2e8ed31961c6cdf645fa74de6bb22e2e5e31b5baf7ef8253f6d80820cdd7b"
BASELINE_FILE_SHA256 = "bdf064d13d770e86d35451f93a9cb7575380718a18ab3bbdae316990c4266e19"
INCIDENT_SHA256 = "3ec1dc47e2e07156d4acc4afd718a6a2ab392ffc90197ae256b70d41f44a4db7"


def _case(cases, name: str) -> dict:
    return next(case for case in cases if case["name"] == name)


def _groups(row) -> frozenset[tuple[str, str]]:
    return _group_pairs(row["groups"].values())


def _corpus_integrity() -> dict:
    assert hashlib.sha256(BASELINE.read_bytes()).hexdigest() == BASELINE_FILE_SHA256, \
        "zamrznutý súbor korpusu sa zmenil"
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert baseline["source_sha256"] == BASELINE_SOURCE_SHA256
    assert baseline["now"] == BASELINE_NOW
    cases = baseline["cases"]
    assert len(cases) == 30 and len({c["name"] for c in cases}) == 30
    assert sum(1 for c in cases for n in c["natives"] if n["start"] is None) == 2, "29 + neznámy čas"
    for raw in cases:
        truth = _truth_pairs(raw["natives"])
        expected = _group_pairs(raw["expect_groups"])
        assert expected <= truth, f"{raw['name']}: expect_groups nie sú pravé dvojice"
        for group in raw["expect_groups"]:
            assert len({mid.split(":")[0] for mid in group}) == len(group), raw["name"]

    holdout = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    assert holdout["schema"] == "surebet-identity-eval-holdout/1"
    assert len(holdout["cases"]) == 12
    for case in holdout["cases"]:
        truth = _truth_pairs(case["natives"])
        expected = _group_pairs(case["expect"]["groups"])
        abstain = _group_pairs(case["expect"].get("abstain") or ())
        assert expected <= truth, case["name"]
        assert abstain <= truth and not (expected & abstain), case["name"]
        assert truth == expected | abstain, f"{case['name']}: každá pravá dvojica má label"
        for group in case["expect"]["groups"]:
            assert len({mid.split(":")[0] for mid in group}) == len(group), case["name"]
    oracle = json.loads(INCIDENT_ORACLE.read_text(encoding="utf-8"))
    assert oracle["replay_sha256"] == INCIDENT_SHA256
    assert all(b["kind"] in ("participant", "competition") for b in oracle["evidence"]), \
        "incident oracle nesmie stáť na externej kotve"
    return {"baseline_cases": len(cases), "holdout_cases": len(holdout["cases"])}


def _baseline() -> dict:
    rows = evaluate_baseline()
    totals = aggregate(rows)
    assert totals["fp"] == 0, totals
    assert totals["expected_fn"] == 0 and totals["expected_tp"] == 14, totals
    assert totals["tp"] >= 14, "žiadna pravá dvojica základu sa nesmie stratiť"
    assert totals["abstentions"] == totals["fn"], totals
    assert (totals["legacy"]["tp"], totals["legacy"]["fp"], totals["legacy"]["fn"]) == (26, 10, 2)
    assert totals["orientation_errors"] == 0 and totals["incomplete_coverage"] == 0
    assert totals["independent"]["tp"] + totals["anchored"]["tp"] == totals["tp"]
    cases = {case["name"]: case for case in baseline_cases()}
    for row in rows:
        case = cases[row["name"]]
        assert row["fp"] == 0, f"{row['name']}: falošné spojenie {sorted(row['predicted_pairs'] - row['truth_pairs'])}"
        assert row["coverage_complete"], row["name"]
        got = _groups(row)
        expected = _group_pairs(case["expect"]["groups"])
        assert expected <= got, (row["name"], sorted(expected - got))
        assert got - row["truth_pairs"] == frozenset(), (row["name"], sorted(got - row["truth_pairs"]))
        for reason in row["abstentions"]:
            assert reason["reason"], (row["name"], reason)
        if case["expect"].get("ambiguous") and got == expected:
            assert row["ambiguous"], f"{row['name']}: chýba diagnostika neistoty"
    return totals


def _holdout() -> dict:
    rows = evaluate_holdout()
    cases = {case["name"]: case for case in holdout_cases()}
    assert len(rows) == len(cases) == 12
    totals = aggregate(rows)
    assert (totals["tp"], totals["fp"], totals["fn"]) == (5, 0, 9), totals
    assert (totals["expected_tp"], totals["expected_fn"]) == (5, 0)
    for row in rows:
        case = cases[row["name"]]
        assert row["fp"] == 0, row["name"]
        assert row["coverage_complete"], row["name"]
        assert _groups(row) == _group_pairs(case["expect"]["groups"]), \
            (row["name"], sorted(_groups(row)), sorted(_group_pairs(case["expect"]["groups"])))
        abstain = _group_pairs(case["expect"].get("abstain") or ())
        assert not (row["predicted_pairs"] & abstain), row["name"]
        if case.get("native_evidence") == "complete":
            assert row["signature_gaps"] == [], (row["name"], row["signature_gaps"])
        outcomes = case["expect"].get("decision_outcomes")
        if outcomes:
            got = {d["outcome"] for d in row["_resolution"].decisions}
            assert set(outcomes) <= got, (row["name"], got)
        if case["expect"].get("ambiguous"):
            assert row["ambiguous"], f"{row['name']}: chýba diagnostika neistoty"
        if "reason" in case["expect"]:
            reasons = ",".join(",".join(d["reasons"]) for d in row["_resolution"].decisions)
            assert case["expect"]["reason"] in reasons, (row["name"], reasons)
        for reason in row["abstentions"]:
            assert reason["reason"], (row["name"], reason)
        want_opp = case["expect"].get("opportunities")
        if want_opp is not None:
            assert sum(f["snapshot_valid"] for f in row["opportunities"]) == want_opp["snapshot_valid"]
            assert sum(f["cross_instance"] for f in row["opportunities"]) == want_opp["cross_instance"]
            assert row["opportunities"] and all(f["legs_expected"] for f in row["opportunities"])
            assert all(f["publish_reason"] is None for f in row["opportunities"] if f["snapshot_valid"])
    proposal = next(row for row in rows if row["name"] == "proposal_not_promoted")
    assert proposal["groups"] == {} and proposal["proposals"] and proposal["registry_unchanged"]
    assert not proposal["predicted_pairs"] & _group_pairs(
        cases["proposal_not_promoted"]["expect"]["abstain"])
    return totals


def _publication_gate() -> dict:
    """Skutočný ingestion Store: kladná publikácia + odmietnutie po zmene strán/zdroja."""
    case = _case(holdout_cases(), "swapped_side_arbitrage_native_leg_ids")
    now = HOLDOUT_NOW
    expected_legs = case["expect"]["opportunity_legs"]
    with tempfile.TemporaryDirectory(prefix="identity-eval-pub-") as td:
        registry_path = Path(td) / "registry.sqlite3"
        register = _registry(registry_path, case["bindings"], ())
        try:
            snap = evidence_snapshot(path=registry_path, now=now)
            assert snap.available
            store = ingestion_store(case, now)
            sources = ingestion_sources(store, ("FortunaSK", "NikeSK"), now)
            res = matcher.resolve_verified(sources, evidence=snap)
            groups = {ev.canonical_id: tuple(sorted(ev.members)) for ev in res.confirmed
                      if len(ev.members) > 1}
            assert set(groups.values()) == {("FortunaSK:sa-f1", "NikeSK:sa-n1")}, groups
            assert res.confirmed[0].orient["NikeSK:sa-n1"] == "swapped"
            sbs = arbitrage.find_surebets(
                res.confirmed, total_stake=100.0, min_profit=1.0,
                max_age_sec=OPPORTUNITY_MAX_AGE, round_to=1.0, now=now)
            assert len(sbs) == 1, [sb.market for sb in sbs]
            sb = sbs[0]
            facts = [{"bookmaker": leg.bookmaker, "outcome": leg.outcome,
                      "fixture": publication.native_fields(leg)["fixture"],
                      "market_id": publication.native_fields(leg)["market_id"],
                      "selection_id": publication.native_fields(leg)["selection_id"]}
                     for leg in sb.legs]
            assert legs_match(facts, expected_legs), facts
            mislabelled = [dict(fact, selection_id="other-selection") if i == 0 else fact
                           for i, fact in enumerate(facts)]
            assert not legs_match(mislabelled, expected_legs)
            assert publication.validate(sb, snap, now, OPPORTUNITY_MAX_AGE) is None
            assert sb.identity_verified
            with patch("time.time", return_value=now):
                assert publication.validate_current([sb], snap, OPPORTUNITY_MAX_AGE, store)
            current_identity_verified = True
            post_scan_current_identity_verified = None
            # natívna hlavička sa po skene zmení (neskoršia oprava strán): stará skupina neplatí
            proof = sb.event.identity_proof
            native = proof.native["NikeSK:sa-n1"]
            native.home, native.away = native.away, native.home
            try:
                assert not matcher.verify_event_group(sb.event, snap)
                assert publication.validate(sb, snap, now, OPPORTUNITY_MAX_AGE) \
                    == "identity_group_unverified"
            finally:
                native.home, native.away = native.away, native.home
            # ten istý Store, novšia dávka: token spojitosti sa zmení aj bez zmeny strán.
            # Je to rejection spojitosti, nie dôkaz orientačného veta; ten dokazuje
            # verify_event_group po zmene natívnej hlavičky vyššie.
            ingestion_store(case, now, store=store, seq=2)
            reason = publication.validate(sb, snap, now, OPPORTUNITY_MAX_AGE,
                                          current=store.authoritative_fixture)
            assert reason in ("continuity_changed", "native_header"), reason
            with patch("time.time", return_value=now):
                assert publication.validate_current([sb], snap, OPPORTUNITY_MAX_AGE, store) is False
            post_scan_current_identity_verified = False
            ingestion_store(case, now, flip=("NikeSK",), store=store, seq=3)
            reason = publication.validate(sb, snap, now, OPPORTUNITY_MAX_AGE,
                                          current=store.authoritative_fixture)
            assert reason in ("continuity_changed", "native_header"), reason
        finally:
            register.close()
    assert sb.identity_verified is False, "neúspešná kontrola nesmie nechať tip overený"
    return {"legs": len(expected_legs), "profit_pct": sb.profit_pct,
            "current_identity_verified": current_identity_verified,
            "post_scan_current_identity_verified": post_scan_current_identity_verified,
            "post_scan_reason": reason}


def _revocation() -> dict:
    case = _case(holdout_cases(), "revoked_participant_binding")
    with tempfile.TemporaryDirectory(prefix="identity-eval-rev-") as td:
        registry_path = Path(td) / "registry.sqlite3"
        register = _registry(registry_path, case["bindings"], ())
        try:
            snap = evidence_snapshot(path=registry_path, now=HOLDOUT_NOW)
            sources = [[event_of(n, HOLDOUT_NOW) for n in case["natives"] if n["book"] == book]
                       for book in ("FortunaSK", "NikeSK")]
            res = matcher.resolve_verified(sources, evidence=snap)
            assert _group_pairs(ev.members for ev in res.confirmed if len(ev.members) > 1) == \
                _group_pairs(case["expect"]["groups"])
            assert register.revoke_verified_binding("participant", "NikeSK", "prematch", "soccer",
                                                    "beta", author="identity_evaluation",
                                                    reason="gold negative")
            fresh = evidence_snapshot(path=registry_path, now=HOLDOUT_NOW)
            res2 = matcher.resolve_verified(sources, evidence=fresh)
            assert not [ev for ev in res2.confirmed if len(ev.members) > 1]
            assert not matcher.verify_event_group(res.confirmed[0], fresh)
        finally:
            register.close()
    return {"revoked": True}


def _incident() -> dict:
    incident = run_incident()
    assert incident["anchor_evidence"] is False
    for variant in incident["variants"]:
        assert (variant["tp"], variant["fp"], variant["fn"]) == (2, 0, 0), variant["groups"]
        assert variant["singles"] == 0
        assert variant["verified"]
        assert variant["orientation"] and all(x == "same" for x in variant["orientation"].values())
        assert variant["ambiguous"] == 0
    candidate, legacy = incident["candidate"], incident["legacy"]
    assert candidate == {"tips": 0, "snapshot_valid": 0, "cross_instance": 0, "unlabelled": 0,
                         "current_identity_verified": None}
    assert legacy["tips"] > 0 and legacy["cross_instance"] == legacy["tips"]
    assert legacy["snapshot_valid"] == 0
    for variant in incident["variants"]:
        for fact in variant["legacy_opportunities"]:
            assert fact["publish_reason"] == "identity_unverified" and not fact["snapshot_valid"]
            assert not fact["identity_valid"]
    return {"variants": len(incident["variants"]), "legacy_tips": legacy["tips"]}


def run() -> None:
    corpus = _corpus_integrity()
    baseline = _baseline()
    holdout = _holdout()
    gate = _publication_gate()
    _revocation()
    incident = _incident()
    print(f"identity evaluation: baseline[TP={baseline['tp']} FP={baseline['fp']} "
          f"FN={baseline['fn']} expected={baseline['expected_tp']}/{baseline['expected_tp'] + baseline['expected_fn']}] "
          f"holdout[TP={holdout['tp']} FP={holdout['fp']} FN={holdout['fn']} "
          f"expected={holdout['expected_tp']}/{holdout['expected_tp'] + holdout['expected_fn']}] "
          f"gate[legs={gate['legs']} profit={gate['profit_pct']}% "
          f"current={gate['current_identity_verified']} "
          f"post={gate['post_scan_current_identity_verified']} {gate['post_scan_reason']}] "
          f"incident[variants={incident['variants']} legacy_tips={incident['legacy_tips']}] "
          f"corpus[base={corpus['baseline_cases']} holdout={corpus['holdout_cases']}]")


if __name__ == "__main__":
    run()
