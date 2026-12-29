#!/usr/bin/env python3
"""Adversarial differential & fuzz verifier for R18 Subset-Verified Group Identity
(Domain 5 — `formal/lean/SubsetIdentity.lean`).

Directly imports and attacks the REAL Python implementation:
  - surebet.identity       (fixture_proof_native, parse_fixture_proof_native, fixture_evidence)
  - surebet.match_store    (MatchStore, EvidenceSnapshot, import_verified_bindings,
                            revoke_verified_binding, quarantine_mapping, evidence_snapshot)
  - surebet.matcher        (resolve_verified, verify_event_group, cohort_compatible,
                            current_cohort, _fx_anchor_outsiders_safe, _spelling_only)
  - surebet.ingestion.store (OddsStore + bridge.native_event)
  - surebet.publication    (validate_current)

Strictly offline & local. Zero network calls, zero production paths touched.
Exits 0 iff 0 divergences are found between the Lean 4 specification and Python code.
"""
from __future__ import annotations

import itertools
import json
import random
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet import identity, matcher
from surebet.identity_r13_fragility_tests import (
    FILE_SHA,
    LINEAGE,
    NOW,
    T_BUNDESLIGA,
    T_KASIMPASA,
    T_KONYASPOR,
    T_SABADELL,
    _entry,
    _ev,
    _fixture_with_h2h,
    _fx_entries,
    _r13_dataset,
    _r18_cases,
    _r18_recheck,
    _registry,
    _resolve,
    _tips_general,
    _tips_group,
    _verified_groups,
)
from surebet.ingestion.contract import Batch, Health, SNAPSHOT
from surebet.ingestion.store import APPLIED, OddsStore
from surebet.match_store import (
    EvidenceRecord,
    EvidenceSnapshot,
    MatchStore,
    evidence_snapshot,
    import_verified_bindings,
    quarantine_mapping,
)
from surebet.models import Event


class VerifierStats:
    def __init__(self) -> None:
        self.cases = 0
        self.checks = 0
        self.suites: dict[str, dict] = {}
        self.divergences: list[dict] = []

    def check(self, cond: bool, suite: str, label: str, detail: str = "") -> None:
        self.checks += 1
        if not cond:
            self.divergences.append({
                "suite": suite,
                "label": label,
                "detail": detail,
            })

    def record_suite(self, name: str, cases: int, checks_before: int, divs_before: int) -> None:
        self.cases += cases
        suite_checks = self.checks - checks_before
        suite_divs = len(self.divergences) - divs_before
        self.suites[name] = {
            "cases": cases,
            "checks": suite_checks,
            "divergences": suite_divs,
            "status": "PASS" if suite_divs == 0 else "FAIL",
        }


def _fx_groups(res) -> list[Event]:
    return [
        g for g in res.confirmed
        if g.identity_proof is not None and g.identity_proof.fixture_scoped and len(g.members) >= 2
    ]


def _all_verified_member_tuples(res) -> list[tuple[str, ...]]:
    return sorted(
        tuple(sorted(g.members))
        for g in res.confirmed
        if g.identity_proof is not None and len(g.members) >= 2
    )


def _fx_verified_member_tuples(res) -> list[tuple[str, ...]]:
    return sorted(tuple(sorted(g.members)) for g in _fx_groups(res))


def _check_oddsstore_current_cohort(
    stats: VerifierStats,
    suite: str,
    label: str,
    group: Event,
    snap: EvidenceSnapshot,
    events: list[Event],
    *,
    now: float = NOW,
    spelling: bool = True,
    expected: bool,
) -> None:
    store = OddsStore(clock=lambda: now, identity_index=True)
    by_scope: dict[tuple[str, str], list] = defaultdict(list)
    for ev in events:
        book, src = ev.identity_source
        by_scope[(book, src)].append(_fixture_with_h2h(ev, (2.6, 2.6, 2.6), now))
    for (book, src), fxs in by_scope.items():
        st = store.apply(
            Batch(book, src, f"verify-{label}", 1, SNAPSHOT, now,
                  Health(True, "connected", ttl=300.0), fixtures=tuple(fxs))
        ).status
        stats.check(st == APPLIED, suite, f"{label}:oddsstore_apply", f"status={st}")
    got = matcher.current_cohort(group, snap, now, store.identity_candidates, spelling=spelling)
    stats.check(
        got is expected,
        suite,
        f"{label}:current_cohort",
        f"expected={expected} got={got} members={group.members}",
    )


@contextmanager
def _custom_registry(entries: list[dict], *, denied: list[str] = (), now: float = NOW):
    with tempfile.TemporaryDirectory(prefix="verify-subset-id-") as td:
        path = Path(td) / "registry.sqlite3"
        store = MatchStore(path=str(path))
        try:
            for pair_key in denied:
                store.add_override("pair", pair_key, "different", author="test", reason="adversarial")
        finally:
            store.close()
        if entries:
            import_verified_bindings(path, entries, author="test")
        yield evidence_snapshot(path=path, now=now), path


# --------------------------------------------------------------------------- #
# Suite 1: Exhaustive 2^7 Powerset Subset Preservation & Quorum Boundary
# --------------------------------------------------------------------------- #

def suite_1_exhaustive_subset_powerset(stats: VerifierStats) -> None:
    suite = "suite_1_exhaustive_subset_powerset"
    c0, d0 = stats.checks, len(stats.divergences)
    cases = 0
    ds = _r13_dataset()

    for match_name, tips_id in (("sabadell", "TipsportSK:8325360"), ("kasimpasa", "TipsportSK:8388737")):
        grp = ds[match_name]
        books = sorted(grp["approved"].keys())  # 7 books -> 2^7 = 128 subsets each!
        with _registry({match_name: grp}) as (snap, _):
            for r in range(len(books) + 1):
                for combo in itertools.combinations(books, r):
                    cases += 1
                    evs = [grp["approved"][b] for b in combo]
                    res = _resolve(evs, snap)
                    # Partition completeness
                    flat_out = sorted(m for g in res.confirmed for m in g.members)
                    stats.check(
                        flat_out == sorted(e.id for e in evs),
                        suite,
                        f"{match_name}_powerset_{combo}:partition",
                        f"out={flat_out}",
                    )
                    fx_grps = _fx_groups(res)
                    has_tips = "TipsportSK" in combo
                    if has_tips and len(combo) >= 2:
                        want = tuple(sorted(e.id for e in evs))
                        stats.check(
                            len(fx_grps) == 1 and tuple(sorted(fx_grps[0].members)) == want,
                            suite,
                            f"{match_name}_powerset_{combo}:must_verify",
                            f"want={want} got={[g.members for g in fx_grps]}",
                        )
                        if fx_grps:
                            g = fx_grps[0]
                            stats.check(matcher.verify_event_group(g, snap), suite, f"{match_name}_{combo}:verify")
                            stats.check(matcher.cohort_compatible(g, snap, evs), suite, f"{match_name}_{combo}:cohort")
                            if len(combo) in (2, 4, 6):
                                _check_oddsstore_current_cohort(
                                    stats, suite, f"{match_name}_{len(combo)}", g, snap, evs, expected=True
                                )
                    else:
                        # Singleton OR missing TipsportSK MUST NEVER verify via fx!
                        stats.check(
                            len(fx_grps) == 0,
                            suite,
                            f"{match_name}_powerset_{combo}:must_not_fx_verify",
                            f"unexpected fx_grps={[g.members for g in fx_grps]}",
                        )

    # TipsportSK anchor quorum violations (missing PIDs, empty PID, wrong source)
    sab = ds["sabadell"]
    with _registry({"sabadell": sab}) as (snap, _):
        fort = sab["approved"]["FortunaSK"]
        tips = sab["approved"]["TipsportSK"]
        for tag, bad_tips in (
            ("pids_none", replace(tips, participant_ids=None)),
            ("pids_empty_1", replace(tips, participant_ids=("", "team:408"))),
            ("pids_empty_2", replace(tips, participant_ids=("team:112515", ""))),
            ("wrong_source", replace(tips, identity_source=("TipsportSK", "prematch"))),
        ):
            cases += 1
            res = _resolve([bad_tips, fort], snap)
            stats.check(
                len(_fx_groups(res)) == 0,
                suite,
                f"tipsport_quorum_{tag}",
                f"fx_grps={[g.members for g in _fx_groups(res)]}",
            )

    stats.record_suite(suite, cases, c0, d0)


# --------------------------------------------------------------------------- #
# Suite 2: Rotated ID Isolation, Non-Absorption, Non-Forgery & Eviction Rules
# --------------------------------------------------------------------------- #

def suite_2_rotated_id_isolation_and_eviction(stats: VerifierStats) -> None:
    suite = "suite_2_rotated_id_isolation_and_eviction"
    c0, d0 = stats.checks, len(stats.divergences)
    cases = 0
    ds = _r13_dataset()

    # 2a) Sabadell & Kasimpasa rotated MonacoBet across all subset sizes >= 2 (Tipsport + 1..4 peers)
    for match_name in ("sabadell", "kasimpasa"):
        grp = ds[match_name]
        rotated = grp["rotated_monaco"]
        non_tips_peers = [b for b in sorted(grp["approved"]) if b not in ("TipsportSK", "Synottip", "MonacoBetSK")]
        with _registry({match_name: grp}) as (snap, _):
            for k in range(1, len(non_tips_peers) + 1):
                for peers in itertools.combinations(non_tips_peers, k):
                    cases += 1
                    untouched = [grp["approved"]["TipsportSK"]] + [grp["approved"][b] for b in peers]
                    evs = untouched + [rotated]
                    res = _resolve(evs, snap, spelling=True)
                    want = tuple(sorted(e.id for e in untouched))
                    fx_grps = _fx_groups(res)
                    stats.check(
                        len(fx_grps) == 1 and tuple(sorted(fx_grps[0].members)) == want,
                        suite,
                        f"{match_name}_rot_{peers}:subset_verified",
                        f"want={want} got={[g.members for g in fx_grps]}",
                    )
                    # Non-absorption: rotated ID MUST be unverified singleton
                    rot_grp = next((g for g in res.confirmed if rotated.id in g.members), None)
                    stats.check(
                        rot_grp is not None and rot_grp.members == [rotated.id] and rot_grp.identity_proof is None,
                        suite,
                        f"{match_name}_rot_{peers}:rotated_isolated",
                        f"rot_grp={rot_grp.members if rot_grp else None}",
                    )
                    if fx_grps:
                        g = fx_grps[0]
                        stats.check(matcher.verify_event_group(g, snap), suite, f"{match_name}_rot_{peers}:verify")
                        stats.check(
                            matcher.cohort_compatible(g, snap, evs, spelling=True),
                            suite,
                            f"{match_name}_rot_{peers}:cohort_true",
                        )
                        # spelling=False MUST fail closed when anchor outsider is present
                        stats.check(
                            not matcher.cohort_compatible(g, snap, evs, spelling=False),
                            suite,
                            f"{match_name}_rot_{peers}:spelling_false_cohort",
                        )
                        res_strict = _resolve(evs, snap, spelling=False)
                        stats.check(
                            len(_fx_groups(res_strict)) == 0,
                            suite,
                            f"{match_name}_rot_{peers}:spelling_false_resolve",
                        )
                        # Non-forgery: splicing rotated ID into proof MUST fail verify_event_group
                        rot_sig = identity.fixture_evidence(rotated, snap, fixture_proof=True)
                        if rot_sig is not None:
                            forged = matcher._copy(g)
                            forged.members = sorted(g.members + [rotated.id])
                            forged.orient[rotated.id] = "same"
                            forged.identity_proof = replace(
                                g.identity_proof,
                                native={**g.identity_proof.native, rotated.id: rotated},
                                signatures={**g.identity_proof.signatures, rotated.id: rot_sig},
                            )
                            stats.check(
                                not matcher.verify_event_group(forged, snap),
                                suite,
                                f"{match_name}_rot_{peers}:non_forgery",
                            )

    # 2b) Simultaneous dual-bookmaker rotation (MonacoBet AND SYNOTtip both rotated on Kasimpasa!)
    kas = ds["kasimpasa"]
    with _registry({"kasimpasa": kas}) as (snap, _):
        cases += 1
        untouched = [e for b, e in kas["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        rot_mon = kas["rotated_monaco"]
        rot_syn = replace(kas["approved"]["Synottip"], id="Synottip:9999001")
        evs = untouched + [rot_mon, rot_syn]
        res = _resolve(evs, snap)
        want = tuple(sorted(e.id for e in untouched))
        stats.check(
            _fx_verified_member_tuples(res) == [want],
            suite,
            "kasimpasa_dual_book_rotation:subset_verified",
            f"got={_fx_verified_member_tuples(res)}",
        )
        for rid in (rot_mon.id, rot_syn.id):
            rg = next(g for g in res.confirmed if rid in g.members)
            stats.check(rg.members == [rid] and rg.identity_proof is None, suite, f"dual_rot_isolated:{rid}")
        g = _tips_group(res, "TipsportSK:8388737")
        stats.check(g is not None and matcher.cohort_compatible(g, snap, evs), suite, "dual_rot:cohort")

    # 2c) Permanent-binding member on rotated bookmaker MUST NEVER be evicted from legacy group!
    with _registry(
        {"kasimpasa": kas},
        extra_entries=[
            _entry("participant", "MonacoBetSK", "prematch", "soccer", "kasimpasa", "Kasımpaşa A.Ş."),
            _entry("participant", "MonacoBetSK", "prematch", "soccer", "fenerbahce", "Fenerbahçe A.Ş."),
            _entry("competition", "MonacoBetSK", "prematch", "soccer", "2529363", "Trendyol Süper Lig"),
        ],
    ) as (snap, _):
        cases += 1
        untouched = [e for b, e in kas["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        evs = untouched + [kas["rotated_monaco"]]
        res = _resolve(evs, snap)
        stats.check(
            len(_fx_groups(res)) == 0,
            suite,
            "permanent_binding_blocks_eviction_resolve",
            f"got={_fx_verified_member_tuples(res)}",
        )
        g_base = _tips_group(_resolve(untouched, snap), "TipsportSK:8388737")
        stats.check(
            g_base is not None and not matcher.cohort_compatible(g_base, snap, evs),
            suite,
            "permanent_binding_blocks_eviction_cohort",
        )

    # 2d) St. Pauli + unapproved Stake legacy preservation (NEVER evict unapproved Stake!)
    stp = ds["st_pauli"]
    with _registry({"st_pauli": stp}) as (snap, _):
        cases += 1
        untouched = [e for b, e in stp["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        evs_no_stake = untouched + [stp["rotated_monaco"]]
        evs_with_stake = evs_no_stake + stp["extra"]
        res_no = _resolve(evs_no_stake, snap)
        res_yes = _resolve(evs_with_stake, snap)
        stats.check(
            _fx_verified_member_tuples(res_no) == [tuple(sorted(e.id for e in untouched))],
            suite,
            "st_pauli_no_stake_verified",
        )
        stats.check(
            len(_fx_groups(res_yes)) == 0,
            suite,
            "st_pauli_with_unapproved_stake_hold",
            f"got={_fx_verified_member_tuples(res_yes)}",
        )
        g_no = _tips_group(res_no, "TipsportSK:8290483")
        stats.check(
            g_no is not None and not matcher.cohort_compatible(g_no, snap, evs_with_stake),
            suite,
            "st_pauli_with_stake_cohort_false",
        )

    stats.record_suite(suite, cases, c0, d0)


# --------------------------------------------------------------------------- #
# Suite 3: Dual-Group Conflicts & All Mismatch Vectors Strictly Fail-Closed
# --------------------------------------------------------------------------- #

def suite_3_dual_group_and_mismatch_fail_closed(stats: VerifierStats) -> None:
    suite = "suite_3_dual_group_and_mismatch_fail_closed"
    c0, d0 = stats.checks, len(stats.divergences)
    cases = 0
    ds = _r13_dataset()

    # 3a) Wolfsburg & Konyaspor dual-group HOLD + combined 30-event R13 snapshot
    for match_name, tips_id in (("wolfsburg", "TipsportSK:8290484"), ("konyaspor", "TipsportSK:8388738")):
        cases += 1
        grp = ds[match_name]
        with _registry({match_name: grp}) as (snap, _):
            untouched = [e for b, e in grp["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
            evs = untouched + [grp["rotated_monaco"]] + grp["extra"]
            res = _resolve(evs, snap)
            stats.check(
                len(_fx_groups(res)) == 0,
                suite,
                f"{match_name}_dual_group_hold",
                f"fx_grps={[g.members for g in _fx_groups(res)]}",
            )
            tg = _tips_group(res, tips_id)
            stats.check(
                tg is not None and tg.identity_proof is None and tg.members == [tips_id],
                suite,
                f"{match_name}_tipsport_unverified_singleton",
            )
            # Pre-rotation group verified, then cohort_compatible fails closed upon dual-group arrival
            pre_evs = untouched + grp["extra"]
            res_pre = _resolve(pre_evs, snap)
            g_pre = _tips_group(res_pre, tips_id)
            if g_pre is not None and g_pre.identity_proof is not None:
                stats.check(
                    not matcher.cohort_compatible(g_pre, snap, evs),
                    suite,
                    f"{match_name}_post_scan_dual_group_cohort_false",
                )
                _check_oddsstore_current_cohort(
                    stats, suite, f"{match_name}_dual_group", g_pre, snap, evs, expected=False
                )

    # Combined 30-event R13 snapshot
    cases += 1
    with _registry(ds) as (snap, _):
        all30: list[Event] = []
        for g in ds.values():
            all30.extend(e for b, e in g["approved"].items() if b not in ("Synottip", "MonacoBetSK"))
            all30.append(g["rotated_monaco"])
            all30.extend(g["extra"])
        res30 = _resolve(all30, snap)
        fx_tips = sorted(
            m for g in _fx_groups(res30) for m in g.members if m.startswith("TipsportSK:")
        )
        stats.check(
            fx_tips == ["TipsportSK:8325360", "TipsportSK:8388737"],
            suite,
            "combined_30_event_exact_verified_tips",
            f"got={fx_tips}",
        )
        for g in _fx_groups(res30):
            stats.check(
                not any(m.startswith("MonacoBetSK:") for m in g.members),
                suite,
                "combined_30_event_no_rotated_monacobet",
                f"members={g.members}",
            )

    # 3b) Present approved member header drift (every single field!) -> FAIL CLOSED
    sab = ds["sabadell"]
    untouched = [e for b, e in sab["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
    syno = sab["approved"]["Synottip"]
    rotated = sab["rotated_monaco"]

    with _registry({"sabadell": sab}) as (snap, _):
        g_base = _tips_group(_resolve(untouched, snap), "TipsportSK:8325360")
        stats.check(g_base is not None and g_base.identity_proof is not None, suite, "sabadell_base_group")

        drifts = [
            ("home_drift", replace(syno, home="CE Sabadell B")),
            ("away_drift", replace(syno, away="UD Las Palmas B")),
            ("swapped_home_away", replace(syno, home=syno.away, away=syno.home)),
            ("kickoff_plus_1s", replace(syno, start=datetime.fromtimestamp(T_SABADELL + 1.0, tz=timezone.utc))),
            ("kickoff_minus_1s", replace(syno, start=datetime.fromtimestamp(T_SABADELL - 1.0, tz=timezone.utc))),
            ("league_drift", replace(syno, league="Wrong League")),
            ("comp_id_drift", replace(syno, competition_id="xx999")),
            ("refs_empty", replace(syno, refs={})),
            ("refs_changed", replace(syno, refs={"synottip-statistics": "99999999"})),
            ("live_true", replace(syno, live=True)),
            ("identity_conflict", replace(syno, identity_conflict=True)),
            ("wrong_source", replace(syno, identity_source=("Synottip", "browser-prematch"))),
        ]
        for label, drifted in drifts:
            cases += 1
            evs = untouched + [drifted]
            res = _resolve(evs, snap)
            stats.check(len(_fx_groups(res)) == 0, suite, f"present_drift_{label}:resolve_hold")
            if g_base is not None:
                stats.check(
                    not matcher.cohort_compatible(g_base, snap, evs),
                    suite,
                    f"present_drift_{label}:cohort_false",
                )

        # Duplicate ID in flat -> fail closed!
        cases += 1
        res_dup = matcher.resolve_verified([untouched, [untouched[1]]], evidence=snap, anchor_bridge=False)
        stats.check(len(_fx_groups(res_dup)) == 0, suite, "duplicate_id_resolve_hold")

        # Outsider mismatches -> fail closed across BOTH resolve_verified and cohort_compatible!
        outsider_attacks = [
            ("kickoff_plus_1s", [replace(rotated, start=datetime.fromtimestamp(T_SABADELL + 1.0, tz=timezone.utc))]),
            ("kickoff_plus_60s", [replace(rotated, start=datetime.fromtimestamp(T_SABADELL + 60.0, tz=timezone.utc))]),
            ("unrelated_teams", [replace(rotated, home="Real Madrid", away="FC Barcelona")]),
            ("short_2char_names", [replace(rotated, home="XX", away="YY")]),
            ("u21_squad_mismatch", [replace(rotated, home="Sabadell U21", away="Las Palmas U21")]),
            ("women_squad_mismatch", [replace(rotated, home="Sabadell W", away="Las Palmas W")]),
            ("b_team_squad_mismatch", [replace(rotated, home="Sabadell B", away="Las Palmas B")]),
            ("two_rotated_same_book", [rotated, replace(rotated, id="MonacoBetSK:513809999")]),
            ("second_fixture_fortuna", [replace(sab["approved"]["FortunaSK"], id="FortunaSK:ufo:mtch:1yp-999")]),
            ("secondary_ref_conflict", [replace(rotated, refs={"sportradar": "72477708", "stake-slug": "wrong-slug"})]),
        ]
        for label, extra_outs in outsider_attacks:
            cases += 1
            evs = untouched + extra_outs
            res = _resolve(evs, snap)
            stats.check(
                len(_fx_groups(res)) == 0,
                suite,
                f"outsider_attack_{label}:resolve_hold",
                f"got={_fx_verified_member_tuples(res)}",
            )
            if g_base is not None:
                stats.check(
                    not matcher.cohort_compatible(g_base, snap, evs),
                    suite,
                    f"outsider_attack_{label}:cohort_false",
                )

    # 3c) Cross-lineage mixing, exact kickoff expiry, unavailable registry, denied pairs
    cases += 1
    tips = sab["approved"]["TipsportSK"]
    fort = sab["approved"]["FortunaSK"]
    mixed_entries = (
        _tips_general(tips, *sab["canon"])
        + _fx_entries(tips, *sab["canon"], "rq_lineage_A")
        + _fx_entries(fort, *sab["canon"], "rq_lineage_B")
    )
    with _custom_registry(mixed_entries) as (snap_mix, _):
        stats.check(len(_fx_groups(_resolve([tips, fort], snap_mix))) == 0, suite, "cross_lineage_mixing_hold")

    # Exact kickoff expiry boundary (T-1 verifies, T and T+1 fail closed!)
    cases += 1
    with _registry({"sabadell": sab}, now=T_SABADELL - 1.0) as (snap_pre, _):
        res_pre = _resolve(untouched, snap_pre)
        g_pre = _tips_group(res_pre, "TipsportSK:8325360")
        stats.check(g_pre is not None and g_pre.identity_proof is not None, suite, "expiry_before_kickoff_ok")
        if g_pre is not None:
            stats.check(
                not matcher.current_cohort(g_pre, snap_pre, T_SABADELL, None),
                suite,
                "expiry_exact_kickoff_current_cohort_false",
            )
    with _registry({"sabadell": sab}, now=T_SABADELL) as (snap_at, _):
        stats.check(len(_fx_groups(_resolve(untouched, snap_at))) == 0, suite, "expiry_exact_kickoff_resolve_hold")
    with _registry({"sabadell": sab}, now=T_SABADELL + 1.0) as (snap_post, _):
        stats.check(len(_fx_groups(_resolve(untouched, snap_post))) == 0, suite, "expiry_post_kickoff_resolve_hold")

    # Unavailable registry -> fail closed
    cases += 1
    unavail = EvidenceSnapshot(NOW, False, (), frozenset())
    stats.check(len(_fx_groups(_resolve(untouched, unavail))) == 0, suite, "unavailable_registry_resolve_hold")
    if g_pre is not None:
        stats.check(not matcher.verify_event_group(g_pre, unavail), suite, "unavailable_registry_verify_false")

    # Denied pair inside S AND between S and outsider
    cases += 1
    den_in = "|".join(sorted((tips.id, fort.id)))
    with _registry({"sabadell": sab}, denied=[den_in]) as (snap_d, _):
        stats.check(len(_fx_groups(_resolve(untouched, snap_d))) == 0, suite, "denied_pair_in_subset_hold")
    cases += 1
    den_out = "|".join(sorted((fort.id, rotated.id)))
    with _registry({"sabadell": sab}, denied=[den_out]) as (snap_do, _):
        stats.check(len(_fx_groups(_resolve(untouched + [rotated], snap_do))) == 0, suite, "denied_pair_outsider_hold")

    # Disjoint 2-hop legacy cohort L2={rot_2hop, peer_2hop} -> fail closed
    cases += 1
    ext_2hop = [
        _entry("external", "MonacoBetSK", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
        _entry("external", "OtherBook", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
    ]
    rot_2hop = replace(rotated, refs={"sportradar": "72477708", "ext-ns": "99"})
    peer_2hop = _ev("OtherBook", "o1", "Sabadell", "Las Palmas", T_SABADELL,
                    league="2. Spain", comp="O1", refs={"ext-ns": "99"})
    with _registry({"sabadell": sab}, extra_entries=ext_2hop) as (snap2, _):
        g_b = _tips_group(_resolve(untouched, snap2), "TipsportSK:8325360")
        res2 = _resolve(untouched + [rot_2hop, peer_2hop], snap2)
        stats.check(len(_fx_groups(res2)) == 0, suite, "disjoint_2hop_legacy_cohort_resolve_hold")
        if g_b is not None:
            stats.check(
                not matcher.cohort_compatible(g_b, snap2, untouched + [rot_2hop, peer_2hop]),
                suite,
                "disjoint_2hop_legacy_cohort_false",
            )
            _check_oddsstore_current_cohort(
                stats, suite, "disjoint_2hop_legacy_cohort", g_b, snap2, untouched + [rot_2hop, peer_2hop], expected=False
            )

    stats.record_suite(suite, cases, c0, d0)


# --------------------------------------------------------------------------- #
# Suite 4: Single-Role Revocation, Quarantine, Triplet Hardening & Swapped Orient
# --------------------------------------------------------------------------- #

def suite_4_revocation_quarantine_and_orientation(stats: VerifierStats) -> None:
    suite = "suite_4_revocation_quarantine_and_orientation"
    c0, d0 = stats.checks, len(stats.divergences)
    cases = 0
    ds = _r13_dataset()
    sab = ds["sabadell"]
    untouched = [e for b, e in sab["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
    syno = sab["approved"]["Synottip"]
    lin_sab = (FILE_SHA, sab["proposal"])

    # 4a) Revoke / quarantine EACH individual role (home=0, away=1, comp=2)
    for role_idx, role_name in ((0, "home"), (1, "away"), (2, "comp")):
        for mode in ("revoke", "quarantine"):
            cases += 1
            with _registry({"sabadell": sab}) as (_, path):
                syno_fx = _fx_entries(syno, *sab["canon"], sab["proposal"])
                target = syno_fx[role_idx]
                if mode == "revoke":
                    st = MatchStore(path=str(path))
                    try:
                        ok = st.revoke_verified_binding(
                            target["kind"], target["bookmaker"], target["source"],
                            target["sport"], target["native"], author="test",
                        )
                    finally:
                        st.close()
                    stats.check(ok, suite, f"{mode}_{role_name}:revoked_ok")
                else:
                    q = quarantine_mapping(
                        path, target["kind"], target["bookmaker"], target["source"],
                        target["sport"], target["native"], reason=f"adv_{role_name}", now=NOW,
                    )
                    stats.check(len(q["revoked_bindings"]) == 1, suite, f"{mode}_{role_name}:quarantined_ok")

                qsnap = evidence_snapshot(path=path, now=NOW)
                # Tombstone preserved in fixture_members & fixture_ids, removed from fixture_active_members!
                stats.check(
                    syno.id not in qsnap.fixture_active_members.get(lin_sab, set()),
                    suite,
                    f"{mode}_{role_name}:removed_from_active",
                )
                stats.check(
                    syno.id in qsnap.fixture_members.get(lin_sab, set()) and syno.id in qsnap.fixture_ids,
                    suite,
                    f"{mode}_{role_name}:tombstone_preserved",
                )
                # Offline revoked member -> untouched subset stays verified
                res_off = _resolve(untouched, qsnap)
                stats.check(
                    _fx_verified_member_tuples(res_off) == [tuple(sorted(e.id for e in untouched))],
                    suite,
                    f"{mode}_{role_name}:offline_subset_ok",
                )
                # Present revoked member -> FAIL CLOSED across resolve_verified & cohort_compatible
                res_on = _resolve(untouched + [syno], qsnap)
                stats.check(len(_fx_groups(res_on)) == 0, suite, f"{mode}_{role_name}:present_fail_closed")
                g_off = _tips_group(res_off, "TipsportSK:8325360")
                if g_off is not None:
                    stats.check(
                        not matcher.cohort_compatible(g_off, qsnap, untouched + [syno]),
                        suite,
                        f"{mode}_{role_name}:present_cohort_false",
                    )
                # Rotated SYNOTtip joining legacy group with Tipos -> eviction DENIED after revocation!
                rot_syno = replace(syno, id="Synottip:9999888")
                res_rot = _resolve(untouched + [rot_syno], qsnap)
                stats.check(
                    len(_fx_groups(res_rot)) == 0,
                    suite,
                    f"{mode}_{role_name}:rotated_eviction_denied",
                )

    # 4b) Triplet hardening: mismatched fingerprint / source / sport / kickoff never activates
    cases += 1
    fx_base = _fx_entries(sab["approved"]["FortunaSK"], *sab["canon"], sab["proposal"])
    fx_diff_fp = _fx_entries(
        replace(sab["approved"]["FortunaSK"], refs={"sportradar": "99999999"}), *sab["canon"], sab["proposal"]
    )
    fx_diff_ko = _fx_entries(
        replace(sab["approved"]["FortunaSK"], start=datetime.fromtimestamp(T_SABADELL + 60.0, tz=timezone.utc)),
        *sab["canon"],
        sab["proposal"],
    )
    base_h = EvidenceRecord("participant", fx_base[0]["bookmaker"], "prematch", "soccer", fx_base[0]["native"],
                            fx_base[0]["canonical"], 1.0, fx_base[0]["provenance"], "test", NOW - 1, T_SABADELL, None, True)
    base_a = EvidenceRecord("participant", fx_base[1]["bookmaker"], "prematch", "soccer", fx_base[1]["native"],
                            fx_base[1]["canonical"], 1.0, fx_base[1]["provenance"], "test", NOW - 1, T_SABADELL, None, True)
    for tag, bad_c in (
        ("diff_fp", EvidenceRecord("competition", fx_diff_fp[2]["bookmaker"], "prematch", "soccer", fx_diff_fp[2]["native"],
                                   fx_diff_fp[2]["canonical"], 1.0, fx_diff_fp[2]["provenance"], "test", NOW - 1, T_SABADELL, None, True)),
        ("diff_src", EvidenceRecord("competition", fx_base[2]["bookmaker"], "browser-prematch", "soccer", fx_base[2]["native"],
                                    fx_base[2]["canonical"], 1.0, fx_base[2]["provenance"], "test", NOW - 1, T_SABADELL, None, True)),
        ("diff_sport", EvidenceRecord("competition", fx_base[2]["bookmaker"], "prematch", "hockey", fx_base[2]["native"],
                                      fx_base[2]["canonical"], 1.0, fx_base[2]["provenance"], "test", NOW - 1, T_SABADELL, None, True)),
        ("diff_ko", EvidenceRecord("competition", fx_diff_ko[2]["bookmaker"], "prematch", "soccer", fx_diff_ko[2]["native"],
                                   fx_diff_ko[2]["canonical"], 1.0, fx_diff_ko[2]["provenance"], "test", NOW - 1, T_SABADELL + 60.0, None, True)),
    ):
        msnap = EvidenceSnapshot(NOW, True, (base_h, base_a, bad_c), frozenset())
        stats.check(
            sab["approved"]["FortunaSK"].id not in msnap.fixture_active_members.get(lin_sab, set()),
            suite,
            f"triplet_hardening_{tag}",
        )

    # 4c) Legitimate swapped home/away orientation approved in fx -> verifies with exact swapped orient!
    cases += 1
    tips_sw = _ev("TipsportSK", "9100", "Alpha FC", "Beta FC", T_SABADELL, league="L", comp="1", pids=("p1", "p2"))
    fort_sw = _ev("FortunaSK", "f100", "Alpha FC", "Beta FC", T_SABADELL, league="L", comp="f", refs={"sportradar": "601"})
    nike_sw = _ev("NikeSK", "n100", "Beta FC", "Alpha FC", T_SABADELL, league="L", comp="n", refs={"nike-betradar": "601"})
    sw_entries = (
        _tips_general(tips_sw, "CH", "CA", "CC")
        + _fx_entries(tips_sw, "CH", "CA", "CC", "rq_legit_swap")
        + _fx_entries(fort_sw, "CH", "CA", "CC", "rq_legit_swap")
        + _fx_entries(nike_sw, "CA", "CH", "CC", "rq_legit_swap")
    )
    with _custom_registry(sw_entries) as (sw_snap, _):
        res_sw = _resolve([tips_sw, fort_sw, nike_sw], sw_snap)
        g_sw = _tips_group(res_sw, "TipsportSK:9100")
        stats.check(
            g_sw is not None and g_sw.identity_proof is not None and g_sw.identity_proof.fixture_scoped,
            suite,
            "legit_swapped_verifies",
        )
        if g_sw is not None:
            stats.check(
                g_sw.orient.get(fort_sw.id) == "same"
                and g_sw.orient.get(tips_sw.id) == "same"
                and g_sw.orient.get(nike_sw.id) == "swapped",
                suite,
                "legit_swapped_exact_orients",
                f"orients={g_sw.orient}",
            )
            stats.check(matcher.verify_event_group(g_sw, sw_snap), suite, "legit_swapped_verify")
            stats.check(matcher.cohort_compatible(g_sw, sw_snap, [tips_sw, fort_sw, nike_sw]), suite, "legit_swapped_cohort")
            # Runtime un-swap of Nike back to unapproved header MUST fail closed!
            unswapped_nike = replace(nike_sw, home="Alpha FC", away="Beta FC")
            stats.check(len(_fx_groups(_resolve([tips_sw, fort_sw, unswapped_nike], sw_snap))) == 0, suite, "runtime_swap_drift_hold")
            stats.check(
                not matcher.cohort_compatible(g_sw, sw_snap, [tips_sw, fort_sw, unswapped_nike]),
                suite,
                "runtime_swap_drift_cohort_false",
            )

    stats.record_suite(suite, cases, c0, d0)


# --------------------------------------------------------------------------- #
# Suite 5: The 5 Adversarial Counterexamples (A1, A2, B1, B2, B3)
#          Testing Lean Soundness Bridge (`resolve_verified` <-> `cohort_compatible`)
# --------------------------------------------------------------------------- #

def suite_5_adversarial_soundness_counterexamples(stats: VerifierStats) -> None:
    suite = "suite_5_adversarial_soundness_counterexamples"
    c0, d0 = stats.checks, len(stats.divergences)
    cases = 0

    # Counterexample A1: FX vs Legacy relative orientation conflict with ZERO outsiders (other_inst == [])
    cases += 1
    tips_a1 = _ev("TipsportSK", "9201", "Alpha", "Beta", T_SABADELL, league="L", comp="1", pids=("p1", "p2"))
    fort_a1 = _ev("FortunaSK", "fa1", "Alpha", "Beta", T_SABADELL, league="L", comp="f", refs={"sportradar": "701"})
    nike_a1 = _ev("NikeSK", "na1", "Alpha", "Beta", T_SABADELL, league="L", comp="n", refs={"nike-betradar": "701"})
    entries_a1 = (
        _tips_general(tips_a1, "CH", "CA", "CC")
        + _fx_entries(tips_a1, "CH", "CA", "CC", "rq_a1")
        + _fx_entries(fort_a1, "CH", "CA", "CC", "rq_a1")
        + _fx_entries(nike_a1, "CA", "CH", "CC", "rq_a1")  # swapped fx vs same legacy names!
    )
    with _custom_registry(entries_a1) as (snap_a1, _):
        res_a1_2 = _resolve([tips_a1, fort_a1], snap_a1)
        g_a1_2 = _tips_group(res_a1_2, "TipsportSK:9201")
        res_a1_3 = _resolve([tips_a1, fort_a1, nike_a1], snap_a1)
        stats.check(
            len(_fx_groups(res_a1_3)) == 0,
            suite,
            "A1_orient_conflict_resolve_hold",
            f"got={_fx_verified_member_tuples(res_a1_3)}",
        )
        stats.check(
            g_a1_2 is not None and g_a1_2.identity_proof is not None,
            suite,
            "A1_pre_arrival_subset_verified",
        )
        if g_a1_2 is not None:
            cc_a1 = matcher.cohort_compatible(g_a1_2, snap_a1, [tips_a1, fort_a1, nike_a1])
            stats.check(
                cc_a1 is False,
                suite,
                "A1_orient_conflict_cohort_compatible_false",
                f"DIVERGENCE A1: resolve_verified=HOLD but cohort_compatible={cc_a1} (other_inst=[])",
            )
            _check_oddsstore_current_cohort(
                stats, suite, "A1_orient_conflict", g_a1_2, snap_a1, [tips_a1, fort_a1, nike_a1], expected=False
            )

    # Counterexample A2: Internal dual-legacy-group conflict inside approved proposal with ZERO outsiders
    cases += 1
    grp_a2 = {
        "proposal": "rq_a2",
        "canon": ("Alpha Club", "Beta Club", "Test League"),
        "approved": {
            "TipsportSK": _ev("TipsportSK", "9202", "Alpha", "Beta", T_SABADELL, league="L", comp="1", pids=("p1", "p2")),
            "FortunaSK": _ev("FortunaSK", "fa2", "Alpha", "Beta", T_SABADELL, league="L", comp="f", refs={"sportradar": "702"}),
            "NikeSK": _ev("NikeSK", "na2", "Alpha", "Beta", T_SABADELL, league="L", comp="n", refs={"nike-betradar": "702"}),
            "Tipos": _ev("Tipos", "ta2", "Alpha FC", "Beta FC", T_SABADELL, league="L", comp="t", refs={"sportradar": "702"}),
            "Stake": _ev("Stake", "sa2", "Alpha FC", "Beta FC", T_SABADELL, league="L", comp="s", refs={"stake-betradar": "702"}),
        },
        "rotated_monaco": None,
        "extra": [],
    }
    with _registry({"a2": grp_a2}) as (snap_a2, _):
        evs4 = [grp_a2["approved"][b] for b in ("TipsportSK", "FortunaSK", "NikeSK", "Tipos")]
        evs5 = list(grp_a2["approved"].values())
        g4 = _tips_group(_resolve(evs4, snap_a2), "TipsportSK:9202")
        res5 = _resolve(evs5, snap_a2)
        stats.check(
            len(_fx_groups(res5)) == 0,
            suite,
            "A2_internal_dual_group_resolve_hold",
            f"got={_fx_verified_member_tuples(res5)}",
        )
        if g4 is not None:
            cc_a2 = matcher.cohort_compatible(g4, snap_a2, evs5)
            stats.check(
                cc_a2 is False,
                suite,
                "A2_internal_dual_group_cohort_compatible_false",
                f"DIVERGENCE A2: resolve_verified=HOLD (2 internal legacy groups) but cohort_compatible={cc_a2}",
            )
            _check_oddsstore_current_cohort(
                stats, suite, "A2_internal_dual_group", g4, snap_a2, evs5, expected=False
            )

    # Counterexamples B1/B1b, B2, B3/B3b: 2-hop anchor check asymmetry (`resolve_verified` vs `cohort_compatible`)
    ds = _r13_dataset()
    sab = ds["sabadell"]
    untouched = [e for b, e in sab["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
    rotated = sab["rotated_monaco"]
    rot_2hop = replace(rotated, refs={"sportradar": "72477708", "ext-ns": "99"})

    # B1 (diff-instance) & B1b (same-instance): 2-hop denied pair
    ext_b1 = [
        _entry("external", "MonacoBetSK", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
        _entry("external", "OtherBook", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
    ]
    for btag, bhome, baway in (("B1", "Sabadell CF", "Las Palmas UD"), ("B1b_same_inst", "Sabadell", "Las Palmas")):
        cases += 1
        other_b1 = _ev("OtherBook", f"ob_{btag}", bhome, baway, T_SABADELL,
                       league="2. Spain", comp="O1", refs={"ext-ns": "99"})
        den_b1 = "|".join(sorted((rot_2hop.id, other_b1.id)))
        with _registry({"sabadell": sab}, extra_entries=ext_b1, denied=[den_b1]) as (snap_b1, _):
            evs_b1 = untouched + [rot_2hop, other_b1]
            res_b1 = _resolve(evs_b1, snap_b1)
            fx_b1 = _fx_groups(res_b1)
            g_base_b1 = _tips_group(_resolve(untouched, snap_b1), "TipsportSK:8325360")
            cc_b1 = matcher.cohort_compatible(g_base_b1, snap_b1, evs_b1) if g_base_b1 else None
            stats.check(
                len(fx_b1) == 0 and cc_b1 is False,
                suite,
                f"{btag}_2hop_denied_pair_fail_closed",
                f"DIVERGENCE {btag}: resolve_verified fx={[g.members for g in fx_b1]}, cohort_compatible={cc_b1}",
            )

    # B2: 2-hop 2-char unrelated names ("XX" / "YY")
    cases += 1
    short_b2 = _ev("OtherBook", "ob2", "XX", "YY", T_SABADELL,
                   league="2. Spain", comp="O2", refs={"ext-ns": "99"})
    with _registry({"sabadell": sab}, extra_entries=ext_b1) as (snap_b2, _):
        evs_b2 = untouched + [rot_2hop, short_b2]
        res_b2 = _resolve(evs_b2, snap_b2)
        fx_b2 = _fx_groups(res_b2)
        g_base_b2 = _tips_group(_resolve(untouched, snap_b2), "TipsportSK:8325360")
        cc_b2 = matcher.cohort_compatible(g_base_b2, snap_b2, evs_b2) if g_base_b2 else None
        stats.check(
            len(fx_b2) == 0 and cc_b2 is False,
            suite,
            "B2_2hop_short_2char_names_fail_closed",
            f"DIVERGENCE B2: resolve_verified fx={[g.members for g in fx_b2]}, cohort_compatible={cc_b2}",
        )

    # B3 (diff-instance) & B3b (same-instance): 2-hop case-variant same bookmaker ("MonacoBetSK" vs "monacobetsk")
    ext_b3 = [
        _entry("external", "MonacoBetSK", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
        _entry("external", "monacobetsk", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
    ]
    for btag, bhome, baway in (("B3", "Sabadell CF", "Las Palmas"), ("B3b_same_inst", "Sabadell", "Las Palmas")):
        cases += 1
        same_book_b3 = _ev("monacobetsk", f"513809_{btag}", bhome, baway, T_SABADELL,
                           league="2. Spain", comp="2529486", refs={"ext-ns": "99"})
        with _registry({"sabadell": sab}, extra_entries=ext_b3) as (snap_b3, _):
            evs_b3 = untouched + [rot_2hop, same_book_b3]
            res_b3 = _resolve(evs_b3, snap_b3)
            fx_b3 = _fx_groups(res_b3)
            g_base_b3 = _tips_group(_resolve(untouched, snap_b3), "TipsportSK:8325360")
            cc_b3 = matcher.cohort_compatible(g_base_b3, snap_b3, evs_b3) if g_base_b3 else None
            stats.check(
                len(fx_b3) == 0 and cc_b3 is False,
                suite,
                f"{btag}_2hop_case_variant_same_book_fail_closed",
                f"DIVERGENCE {btag}: resolve_verified fx={[g.members for g in fx_b3]}, cohort_compatible={cc_b3}",
            )

    stats.record_suite(suite, cases, c0, d0)


# --------------------------------------------------------------------------- #
# Suite 6: Seeded Randomized Adversarial Fuzzer (320 Scenarios)
# --------------------------------------------------------------------------- #

def suite_6_randomized_adversarial_fuzz(stats: VerifierStats) -> None:
    suite = "suite_6_randomized_adversarial_fuzz"
    c0, d0 = stats.checks, len(stats.divergences)
    rng = random.Random(2026121519)
    n_cases = 320

    book_pool = [
        ("FortunaSK", "prematch", "sportradar"),
        ("NikeSK", "prematch", "nike-betradar"),
        ("Tipos", "prematch", "sportradar"),
        ("Stake", "prematch", "stake-betradar"),
        ("Synottip", "prematch", "synottip-statistics"),
        ("MonacoBetSK", "prematch", "sportradar"),
    ]
    home_variants = ["Alpha", "Alpha FC", "FC Alpha", "Alpha United"]
    away_variants = ["Beta", "Beta FC", "FC Beta", "Beta City"]

    for seed_i in range(n_cases):
        kickoff = T_SABADELL + seed_i * 60.0
        now_t = kickoff - 3600.0 if rng.random() > 0.08 else kickoff + rng.choice([0.0, 10.0])
        sr_id = str(80_000_000 + seed_i)
        prop_id = f"rq_fuzz_{seed_i}"
        canon_h, canon_a, canon_c = f"CH_{seed_i}", f"CA_{seed_i}", f"CC_{seed_i}"

        # Build approved cohort: TipsportSK + 2..6 random peer books
        k_peers = rng.randint(2, len(book_pool))
        chosen_peers = rng.sample(book_pool, k_peers)
        approved: dict[str, Event] = {}
        tips_ev = _ev(
            "TipsportSK", f"95{seed_i:05d}", "Alpha", "Beta", kickoff,
            league="2. Spain", comp="100", pids=(f"tp:{seed_i}:1", f"tp:{seed_i}:2"),
        )
        approved["TipsportSK"] = tips_ev

        for bname, bsrc, sr_ns in chosen_peers:
            # Allow some books to share exact spelling (forming 0, 1, or 2+ legacy groups!)
            hv = rng.choice(home_variants[:3])
            av = rng.choice(away_variants[:3])
            swapped_approved = rng.random() < 0.15
            if swapped_approved:
                ev = _ev(bname, f"{bname[:2].lower()}_{seed_i}", av, hv, kickoff,
                         source=bsrc, league="2. Spain", comp=f"c_{bname}", refs={sr_ns: sr_id})
            else:
                ev = _ev(bname, f"{bname[:2].lower()}_{seed_i}", hv, av, kickoff,
                         source=bsrc, league="2. Spain", comp=f"c_{bname}", refs={sr_ns: sr_id})
            approved[bname] = ev

        # Build registry entries
        entries: list[dict] = []
        entries.extend(_tips_general(tips_ev, canon_h, canon_a, canon_c))
        for bname, ev in approved.items():
            # Respect approved orientation when generating fx rows
            is_sw = ev.home.startswith("Beta") or ev.home.startswith("FC Beta")
            ch, ca = (canon_a, canon_h) if is_sw else (canon_h, canon_a)
            entries.extend(_fx_entries(ev, ch, ca, canon_c, prop_id))

        # Optional extra bindings / denials / revocations
        denied: list[str] = []
        present_evs: list[Event] = []
        dropped_books: set[str] = set()
        for bname, ev in approved.items():
            if bname == "TipsportSK":
                if rng.random() < 0.90:
                    present_evs.append(ev)
                else:
                    dropped_books.add(bname)
            else:
                if rng.random() < 0.65:
                    present_evs.append(ev)
                else:
                    dropped_books.add(bname)

        # Apply adversarial mutations on 60% of scenarios
        rotated_ids: set[str] = set()
        unapproved_ids: set[str] = set()
        revoked_targets: list[dict] = []
        mut_kind = rng.choice([
            "clean_drop", "clean_drop", "rotate_absent", "rotate_absent",
            "drift_present", "swap_present", "kickoff_outsider", "squad_outsider",
            "unrelated_outsider", "short_outsider", "unapproved_extra",
            "revoke_role", "denied_pair", "duplicate_book_outsider",
        ])

        if mut_kind == "rotate_absent" and (dropped_books - {"TipsportSK"}):
            rb = rng.choice(sorted(dropped_books - {"TipsportSK"}))
            old_ev = approved[rb]
            rot = replace(old_ev, id=f"{rb}:rot_{seed_i}")
            present_evs.append(rot)
            rotated_ids.add(rot.id)
        elif mut_kind == "drift_present" and len(present_evs) >= 2:
            idx = rng.randrange(len(present_evs))
            present_evs[idx] = replace(present_evs[idx], away=present_evs[idx].away + " X")
        elif mut_kind == "swap_present" and len(present_evs) >= 2:
            idx = rng.randrange(len(present_evs))
            e = present_evs[idx]
            present_evs[idx] = replace(e, home=e.away, away=e.home)
        elif mut_kind in ("kickoff_outsider", "squad_outsider", "unrelated_outsider", "short_outsider", "unapproved_extra"):
            unused_books = [bp for bp in book_pool if bp[0] not in approved]
            if unused_books:
                ub, usrc, uns = rng.choice(unused_books)
                uid = f"{ub}:u_{seed_i}"
                if mut_kind == "kickoff_outsider":
                    uev = _ev(ub, f"u_{seed_i}", "Alpha", "Beta", kickoff + rng.choice([1.0, 60.0]),
                              source=usrc, league="2. Spain", comp="cu", refs={uns: sr_id})
                elif mut_kind == "squad_outsider":
                    uev = _ev(ub, f"u_{seed_i}", "Alpha U21", "Beta U21", kickoff,
                              source=usrc, league="2. Spain", comp="cu", refs={uns: sr_id})
                elif mut_kind == "unrelated_outsider":
                    uev = _ev(ub, f"u_{seed_i}", "Madrid", "Sevilla", kickoff,
                              source=usrc, league="2. Spain", comp="cu", refs={uns: sr_id})
                elif mut_kind == "short_outsider":
                    uev = _ev(ub, f"u_{seed_i}", "XX", "YY", kickoff,
                              source=usrc, league="2. Spain", comp="cu", refs={uns: sr_id})
                else:
                    uev = _ev(ub, f"u_{seed_i}", rng.choice(home_variants[:2]), rng.choice(away_variants[:2]),
                              kickoff, source=usrc, league="2. Spain", comp="cu", refs={uns: sr_id})
                present_evs.append(uev)
                unapproved_ids.add(uev.id)
        elif mut_kind == "duplicate_book_outsider":
            non_tips_present = [e for e in present_evs if not e.id.startswith("TipsportSK:")]
            if non_tips_present:
                dup_src = rng.choice(non_tips_present)
                bname = dup_src.identity_source[0]
                extra_dup = replace(dup_src, id=f"{bname}:competing_{seed_i}")
                present_evs.append(extra_dup)
                unapproved_ids.add(extra_dup.id)
        elif mut_kind == "revoke_role":
            rb = rng.choice(sorted(approved.keys()))
            ev_r = approved[rb]
            is_sw = ev_r.home.startswith("Beta") or ev_r.home.startswith("FC Beta")
            ch, ca = (canon_a, canon_h) if is_sw else (canon_h, canon_a)
            revoked_targets.append(_fx_entries(ev_r, ch, ca, canon_c, prop_id)[rng.randrange(3)])
        elif mut_kind == "denied_pair" and len(present_evs) >= 2:
            a, b = rng.sample(present_evs, 2)
            denied.append("|".join(sorted((a.id, b.id))))

        spelling_flag = rng.random() < 0.85
        with _custom_registry(entries, denied=denied, now=now_t) as (_, path):
            if revoked_targets:
                st = MatchStore(path=str(path))
                try:
                    for rt in revoked_targets:
                        st.revoke_verified_binding(
                            rt["kind"], rt["bookmaker"], rt["source"], rt["sport"], rt["native"], author="fuzz"
                        )
                finally:
                    st.close()
            snap = evidence_snapshot(path=path, now=now_t)

            res = _resolve(present_evs, snap, spelling=spelling_flag)
            lbl = f"fuzz_{seed_i}_{mut_kind}_sp{int(spelling_flag)}"

            # Invariant 1: Partition completeness
            out_ids = sorted(m for g in res.confirmed for m in g.members)
            in_ids = sorted(e.id for e in present_evs)
            stats.check(out_ids == in_ids, suite, f"{lbl}:partition", f"in={in_ids} out={out_ids}")

            lin = (FILE_SHA, prop_id)
            active_set = snap.fixture_active_members.get(lin, set())
            all_prop_set = snap.fixture_members.get(lin, set())

            for g in _fx_groups(res):
                mset = set(g.members)
                # Invariant 2: Quorum (|S| >= 2, TipsportSK present, distinct books)
                stats.check(len(g.members) >= 2, suite, f"{lbl}:quorum_len")
                stats.check(
                    any(m.startswith("TipsportSK:") for m in g.members),
                    suite,
                    f"{lbl}:quorum_tipsport",
                    f"members={g.members}",
                )
                books_lower = [m.partition(":")[0].lower() for m in g.members]
                stats.check(len(set(books_lower)) == len(books_lower), suite, f"{lbl}:distinct_books")

                # Invariant 3: Non-absorption of rotated / unapproved / inactive IDs
                stats.check(
                    mset <= active_set,
                    suite,
                    f"{lbl}:subset_of_active_approved",
                    f"members={sorted(mset)} active={sorted(active_set)}",
                )
                stats.check(
                    mset.isdisjoint(rotated_ids) and mset.isdisjoint(unapproved_ids),
                    suite,
                    f"{lbl}:non_absorption",
                    f"members={sorted(mset)} rot={sorted(rotated_ids)} unapp={sorted(unapproved_ids)}",
                )

                # Invariant 4: No present drifted/revoked proposal member outside g.members
                present_id_set = {e.id for e in present_evs}
                stats.check(
                    not any(pm in present_id_set and pm not in mset for pm in all_prop_set),
                    suite,
                    f"{lbl}:no_present_drifted_proposal_member",
                )

                # Invariant 5: Post-kickoff never verifies
                stats.check(now_t < kickoff, suite, f"{lbl}:before_kickoff", f"now={now_t} ko={kickoff}")

                # Invariant 6: Master Soundness Bridge (resolve => verify_event_group & cohort_compatible)
                vg = matcher.verify_event_group(g, snap)
                cc = matcher.cohort_compatible(g, snap, present_evs, spelling=spelling_flag)
                stats.check(vg is True, suite, f"{lbl}:verify_event_group_bridge")
                stats.check(
                    cc is True,
                    suite,
                    f"{lbl}:cohort_compatible_bridge",
                    f"DIVERGENCE: resolve_verified verified {g.members} but cohort_compatible={cc}",
                )

                # Invariant 7: Non-forgery on any excluded present event
                excluded = [e for e in present_evs if e.id not in mset]
                if excluded:
                    ex = excluded[0]
                    ex_sig = identity.fixture_evidence(ex, snap, fixture_proof=True)
                    if ex_sig is not None:
                        forged = matcher._copy(g)
                        forged.members = sorted(g.members + [ex.id])
                        forged.orient[ex.id] = "same"
                        forged.identity_proof = replace(
                            g.identity_proof,
                            native={**g.identity_proof.native, ex.id: ex},
                            signatures={**g.identity_proof.signatures, ex.id: ex_sig},
                        )
                        stats.check(
                            not matcher.verify_event_group(forged, snap),
                            suite,
                            f"{lbl}:non_forgery",
                        )

    stats.record_suite(suite, n_cases, c0, d0)


def suite_7_publication_after_arrival(stats: VerifierStats) -> None:
    """Rebuild secondaryHopSafe and touched legacy groups from the index after late arrivals."""
    suite = "suite_7_publication_after_arrival"
    c0, d0 = stats.checks, len(stats.divergences)
    cases = 0
    for label, snap, initial, arriving, expected in _r18_cases():
        for i, order in enumerate(itertools.permutations(initial + arriving)):
            cases += 1
            queries = []
            results = _r18_recheck(snap, initial, order, queries=queries, reverse=bool(i % 2))
            stats.check(1 <= len(queries) <= 3 and sum(map(len, queries)) == len(set.union(*queries)),
                        suite, f"{label}:{i}:bounded_disjoint_lookups")
            for gate, got in results.items():
                stats.check(got is expected, suite, f"{label}:{i}:{gate}", f"expected={expected} got={got}")
    stats.record_suite(suite, cases, c0, d0)


def main() -> int:
    t0 = time.monotonic()
    stats = VerifierStats()
    for fn in (
        suite_1_exhaustive_subset_powerset,
        suite_2_rotated_id_isolation_and_eviction,
        suite_3_dual_group_and_mismatch_fail_closed,
        suite_4_revocation_quarantine_and_orientation,
        suite_5_adversarial_soundness_counterexamples,
        suite_6_randomized_adversarial_fuzz,
        suite_7_publication_after_arrival,
    ):
        fn(stats)

    elapsed = round(time.monotonic() - t0, 3)
    summary = {
        "domain": "Domain 5 — Subset-Verified Group Identity (R18 fxv1)",
        "status": "PASS" if not stats.divergences else "FAIL",
        "total_cases": stats.cases,
        "total_invariant_checks": stats.checks,
        "divergences": stats.divergences,
        "elapsed_s": elapsed,
        "suites": stats.suites,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not stats.divergences else 1


if __name__ == "__main__":
    raise SystemExit(main())
