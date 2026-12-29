"""Adversarial R13 replay tests for verified-group (fxv1) subset & anchor-outsider safety.

Reproduces the exact R13 5-group scenarios (Sabadell 8325360, Kasimpasa 8388737,
St. Pauli 8290483, Wolfsburg 8290484, Konyaspor 8388738) self-contained offline:
  - offline approved bookmaker (SYNOTtip) keeps untouched approved subset verified;
  - rotated native ID (MonacoBet 513805815 -> 513807387, 513805796 -> 513807325, ...)
    keeps untouched approved subset verified while cleanly demoting the rotated ID
    to unverified / diagnostic_candidate (NEVER silently absorbed);
  - dual-group conflicts (Wolfsburg, Konyaspor) stay strictly fail-closed (HOLD);
  - participant / competition / kickoff / squad / ref / competing-ID / drifted-header
    / revocation / denial mismatches fail closed across resolve_verified,
    verify_event_group, cohort_compatible, current_cohort, publication.validate_current,
    and Inspector ArbSearch / OverlapProducer;
  - anchor_bridge remains strictly OFF.
"""
from __future__ import annotations

import json
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import arbitrage, identity, matcher, publication
from .ingestion import bridge
from .ingestion.contract import (
    Batch, Fixture, Health, Market, NOT_APPLICABLE, OPEN, REGULATION, SNAPSHOT,
    Selection, Semantics, WINNER,
)
from .ingestion.store import APPLIED, OddsStore
from .inspector import confidence
from .inspector.arb import ArbSearch
from .inspector.hub import Snapshot
from .inspector.overlap_export import OverlapProducer
from .match_store import (
    MatchStore, evidence_snapshot, import_verified_bindings, quarantine_mapping, revoke_verified_binding,
)
from .models import Event

# Anchor base timestamp safely in the future so import_verified_bindings valid_until checks never expire.
_BASE = max(1_900_000_000.0, float((int(time.time()) // 3600 + 720) * 3600))
NOW = _BASE - 3600.0
T_KASIMPASA = _BASE
T_KONYASPOR = _BASE + 63_000.0
T_BUNDESLIGA = _BASE + 68_400.0
T_SABADELL = _BASE + 72_000.0

FILE_SHA = "sha256:c99e4b183d2965f097fe985824d5c90f93ce31d98de097130f2990dbf2892b08"
LINEAGE = {
    "authority": "owner checklist",
    "source_record": FILE_SHA + "#r13",
    "origins": ["owner-provided event list", "native header capture"],
    "attested_by": "test",
    "subject": "r13_verified_group_fragility",
}


def _prov(proposal: str) -> str:
    return json.dumps({"file": FILE_SHA, "proposal": proposal}, sort_keys=True)


def _ev(
    book: str,
    fid: str,
    home: str,
    away: str,
    start: float,
    *,
    source: str | None = None,
    sport: str = "soccer",
    league: str = "",
    comp: str | None = None,
    pids: tuple[str, str] | None = None,
    refs: dict[str, str] | None = None,
    live: bool = False,
) -> Event:
    src = source or ("prematch-cdp" if book == "TipsportSK" else "prematch")
    return Event(
        f"{book}:{fid}",
        sport,
        league,
        home,
        away,
        datetime.fromtimestamp(start, tz=timezone.utc),
        live=live,
        competition_id=comp,
        participant_ids=pids,
        refs=dict(refs or {}),
        start_real=True,
        identity_source=(book, src),
    )


def _entry(
    kind: str,
    book: str,
    source: str,
    sport: str,
    native: str,
    canonical: str,
    *,
    valid_until: float | None = None,
    provenance: str = "r13_test",
) -> dict:
    return {
        "kind": kind,
        "bookmaker": book,
        "source": source,
        "sport": sport,
        "native": native,
        "canonical": canonical,
        "provenance": provenance,
        "valid_until": valid_until,
        "lineage": dict(LINEAGE),
    }


def _fx_entries(ev: Event, canon_h: str, canon_a: str, canon_c: str, proposal: str) -> list[dict]:
    book, source = ev.identity_source
    fid = ev.id[len(book) + 1 :]
    start = ev.start.timestamp()
    kw = dict(
        fixture_id=fid,
        start=start,
        home=ev.home,
        away=ev.away,
        sport=ev.sport,
        league=ev.league,
        competition_id=ev.competition_id,
        refs=dict(ev.refs),
        participant_ids=ev.participant_ids,
    )
    prov = _prov(proposal)
    return [
        _entry("participant", book, source, ev.sport, identity.fixture_proof_native("home", **kw),
               canon_h, valid_until=start, provenance=prov),
        _entry("participant", book, source, ev.sport, identity.fixture_proof_native("away", **kw),
               canon_a, valid_until=start, provenance=prov),
        _entry("competition", book, source, ev.sport, identity.fixture_proof_native("comp", **kw),
               canon_c, valid_until=start, provenance=prov),
    ]


def _tips_general(ev: Event, canon_h: str, canon_a: str, canon_c: str) -> list[dict]:
    assert ev.participant_ids and ev.competition_id
    return [
        _entry("participant_id", "TipsportSK", "prematch-cdp", ev.sport, ev.participant_ids[0], canon_h),
        _entry("participant_id", "TipsportSK", "prematch-cdp", ev.sport, ev.participant_ids[1], canon_a),
        _entry("competition", "TipsportSK", "prematch-cdp", ev.sport, ev.competition_id, canon_c),
    ]


def _r13_dataset():
    """Exact 5-group R13 scenarios: approved R6 cohorts + rotated MonacoBet + unapproved Stake."""
    # 1) Sabadell vs Las Palmas (7 approved)
    sabadell_approved = {
        "TipsportSK": _ev("TipsportSK", "8325360", "Sabadell", "Las Palmas", T_SABADELL,
                          league="2. španielska liga", comp="112", pids=("team:112515", "team:408")),
        "FortunaSK": _ev("FortunaSK", "ufo:mtch:1yp-015", "CE Sabadell", "Las Palmas", T_SABADELL,
                         league="2. Španielsko", comp="ufo:tour:00-0et",
                         pids=("ufo:team:00-01rt", "ufo:team:00-065b"), refs={"sportradar": "72477708"}),
        "NikeSK": _ev("NikeSK", "1018299171", "Sabadell", "UD Las Palmas", T_SABADELL,
                      league="Španielsko II. liga", comp="39", refs={"nike-betradar": "72477708"}),
        "Tipos": _ev("Tipos", "3038697", "CE Sabadell FC", "UD Las Palmas", T_SABADELL,
                     league="Španielsko / LaLiga 2", comp="xx376", refs={"sportradar": "72477708"}),
        "Stake": _ev("Stake", "c01910b4-9083-4cfe-9c12-82c0d2fa1244", "CE Sabadell FC", "Las Palmas", T_SABADELL,
                     league="Spain La Liga 2", comp="e9a30c04-4f8f-4548-b3cf-aed23e1b1996",
                     refs={"stake-slug": "46942995-ce-sabadell-fc-las-palmas", "stake-betradar": "72477708"}),
        "Synottip": _ev("Synottip", "3963088", "CE Sabadell FC", "UD Las Palmas", T_SABADELL,
                        league="Španielsko / LaLiga 2", comp="xx174", refs={"synottip-statistics": "72477708"}),
        "MonacoBetSK": _ev("MonacoBetSK", "513805815", "Sabadell", "Las Palmas", T_SABADELL,
                           league="2. španielska liga", comp="2529486", refs={"sportradar": "72477708"}),
    }
    sabadell_rotated_monaco = _ev("MonacoBetSK", "513807387", "Sabadell", "Las Palmas", T_SABADELL,
                                  league="2. španielska liga", comp="2529486", refs={"sportradar": "72477708"})

    # 2) Kasimpasa vs Fenerbahce (7 approved)
    kasimpasa_approved = {
        "TipsportSK": _ev("TipsportSK", "8388737", "Kasimpasa", "Fenerbahce", T_KASIMPASA,
                          league="1. turecká liga", comp="142", pids=("team:61195", "team:884")),
        "FortunaSK": _ev("FortunaSK", "ufo:mtch:1yp-00k", "Kasimpasa", "Fenerbahce", T_KASIMPASA,
                         league="1. Turecko", comp="ufo:tour:00-0eq",
                         pids=("ufo:team:00-05tm", "ufo:team:00-02la"), refs={"sportradar": "72723396"}),
        "NikeSK": _ev("NikeSK", "1017018234", "Kasimpasa", "Fenerbahce", T_KASIMPASA,
                      league="Turecko I. liga", comp="28", refs={"nike-betradar": "72723396"}),
        "Tipos": _ev("Tipos", "3033400", "Kasimpasa", "Fenerbahce", T_KASIMPASA,
                     league="Turecko / Super Lig", comp="xx317", refs={"sportradar": "72723396"}),
        "Stake": _ev("Stake", "ece84dcb-6443-41e0-b701-4ec8ddc6f747", "Kasimpasa Istanbul", "Fenerbahce Istanbul",
                     T_KASIMPASA, league="Turkiye Super Lig", comp="7c8f1f6c-af86-4a06-89bd-f4aed659837b",
                     refs={"stake-slug": "46942788-kasimpasa-istanbul-fenerbahce-istanbul",
                           "stake-betradar": "72723396"}),
        "Synottip": _ev("Synottip", "3956527", "Kasimpasa", "Fenerbahce", T_KASIMPASA,
                        league="Turecko / Super Lig", comp="xx641", refs={"synottip-statistics": "72723396"}),
        "MonacoBetSK": _ev("MonacoBetSK", "513805796", "Kasimpasa", "Fenerbahce", T_KASIMPASA,
                           league="1. turecká liga", comp="2529363", refs={"sportradar": "72723396"}),
    }
    kasimpasa_rotated_monaco = _ev("MonacoBetSK", "513807325", "Kasimpasa", "Fenerbahce", T_KASIMPASA,
                                   league="1. turecká liga", comp="2529363", refs={"sportradar": "72723396"})

    # 3) St. Pauli vs Hertha (6 approved; Stake NOT in original 6)
    st_pauli_approved = {
        "TipsportSK": _ev("TipsportSK", "8290483", "St. Pauli", "Hertha Berlin", T_BUNDESLIGA,
                          league="2. nemecká liga", comp="106", pids=("team:223", "team:706")),
        "FortunaSK": _ev("FortunaSK", "ufo:mtch:1yo-021", "St.Pauli", "Hertha", T_BUNDESLIGA,
                         league="2. Nemecko", comp="ufo:tour:00-0e6",
                         pids=("ufo:team:00-01xj", "ufo:team:00-01xl"), refs={"sportradar": "72514052"}),
        "NikeSK": _ev("NikeSK", "1016976194", "St. Pauli", "Hertha Berlin", T_BUNDESLIGA,
                      league="Nemecko II. liga", comp="16", refs={"nike-betradar": "72514052"}),
        "Tipos": _ev("Tipos", "3034694", "St. Pauli", "Hertha BSC", T_BUNDESLIGA,
                     league="Nemecko / 2. Bundesliga", comp="xx374", refs={"sportradar": "72514052"}),
        "Synottip": _ev("Synottip", "3958647", "St. Pauli", "Hertha BSC", T_BUNDESLIGA,
                        league="Nemecko / 2. Bundesliga", comp="xx85", refs={"synottip-statistics": "72514052"}),
        "MonacoBetSK": _ev("MonacoBetSK", "513805747", "St. Pauli", "Hertha", T_BUNDESLIGA,
                           league="2. nemecká liga", comp="2529416", refs={"sportradar": "72514052"}),
    }
    st_pauli_rotated_monaco = _ev("MonacoBetSK", "513807370", "St. Pauli", "Hertha", T_BUNDESLIGA,
                                  league="2. nemecká liga", comp="2529416", refs={"sportradar": "72514052"})
    st_pauli_stake = _ev("Stake", "402416f9-c08f-4bb9-8b47-00df2b4d5fc3", "St. Pauli", "Hertha BSC", T_BUNDESLIGA,
                         league="Germany 2nd Bundesliga", comp="dd0299ce-a315-48ab-b89e-4f3e5333f4dc",
                         refs={"stake-slug": "1797681600000-st-pauli-hertha-bsc", "stake-betradar": "72514052"})

    # 4) Wolfsburg vs Bielefeld (6 approved; Stake NOT in original 6; R13 dual legacy group HOLD)
    wolfsburg_approved = {
        "TipsportSK": _ev("TipsportSK", "8290484", "Wolfsburg", "Bielefeld", T_BUNDESLIGA,
                          league="2. nemecká liga", comp="106", pids=("team:703", "team:241")),
        "FortunaSK": _ev("FortunaSK", "ufo:mtch:1yo-020", "Wolfsburg", "Bielefeld", T_BUNDESLIGA,
                         league="2. Nemecko", comp="ufo:tour:00-0e6",
                         pids=("ufo:team:00-01xh", "ufo:team:00-01yd"), refs={"sportradar": "72514050"}),
        "NikeSK": _ev("NikeSK", "1016976197", "VfL Wolfsburg", "Arminia Bielefeld", T_BUNDESLIGA,
                      league="Nemecko II. liga", comp="16", refs={"nike-betradar": "72514050"}),
        "Tipos": _ev("Tipos", "3034696", "VfL Wolfsburg", "Arminia Bielefeld", T_BUNDESLIGA,
                     league="Nemecko / 2. Bundesliga", comp="xx374", refs={"sportradar": "72514050"}),
        "Synottip": _ev("Synottip", "3958667", "VfL Wolfsburg", "Arminia Bielefeld", T_BUNDESLIGA,
                        league="Nemecko / 2. Bundesliga", comp="xx85", refs={"synottip-statistics": "72514050"}),
        "MonacoBetSK": _ev("MonacoBetSK", "513805749", "Wolfsburg", "Arminia Bielefeld", T_BUNDESLIGA,
                           league="2. nemecká liga", comp="2529416", refs={"sportradar": "72514050"}),
    }
    wolfsburg_rotated_monaco = _ev("MonacoBetSK", "513807372", "Wolfsburg", "Arminia Bielefeld", T_BUNDESLIGA,
                                   league="2. nemecká liga", comp="2529416", refs={"sportradar": "72514050"})
    wolfsburg_stake = _ev("Stake", "72a676e6-5fc5-4a31-a286-4c4f0f8009b2", "Wolfsburg", "Arminia Bielefeld",
                          T_BUNDESLIGA, league="Germany 2nd Bundesliga",
                          comp="dd0299ce-a315-48ab-b89e-4f3e5333f4dc",
                          refs={"stake-slug": "1797681600000-wolfsburg-arminia-bielefeld",
                                "stake-betradar": "72514050"})

    # 5) Konyaspor vs Eyupspor (6 approved; Stake NOT in original 6; R13 dual legacy group HOLD)
    konyaspor_approved = {
        "TipsportSK": _ev("TipsportSK", "8388738", "Konyaspor", "Eyupspor", T_KONYASPOR,
                          league="1. turecká liga", comp="142", pids=("team:385", "team:159358")),
        "FortunaSK": _ev("FortunaSK", "ufo:mtch:1yo-008", "Konyaspor", "Eyupspor", T_KONYASPOR,
                         league="1. Turecko", comp="ufo:tour:00-0eq",
                         pids=("ufo:team:00-02n1", "ufo:team:00-06hq"), refs={"sportradar": "72723404"}),
        "NikeSK": _ev("NikeSK", "1017015006", "Konyaspor", "Eyüpspor", T_KONYASPOR,
                      league="Turecko I. liga", comp="28", refs={"nike-betradar": "72723404"}),
        "Tipos": _ev("Tipos", "3034693", "Konyaspor", "Eyüpspor", T_KONYASPOR,
                     league="Turecko / Super Lig", comp="xx317", refs={"sportradar": "72723404"}),
        "Synottip": _ev("Synottip", "3958634", "Konyaspor", "Eyüpspor", T_KONYASPOR,
                        league="Turecko / Super Lig", comp="xx641", refs={"synottip-statistics": "72723404"}),
        "MonacoBetSK": _ev("MonacoBetSK", "513805813", "Konyaspor", "Eyupspor", T_KONYASPOR,
                           league="1. turecká liga", comp="2529363", refs={"sportradar": "72723404"}),
    }
    konyaspor_rotated_monaco = _ev("MonacoBetSK", "513807367", "Konyaspor", "Eyupspor", T_KONYASPOR,
                                   league="1. turecká liga", comp="2529363", refs={"sportradar": "72723404"})
    konyaspor_stake = _ev("Stake", "863e78aa-9cd3-4f53-8f19-b0f0c1cf6919", "Konyaspor", "Eyupspor", T_KONYASPOR,
                          league="Turkiye Super Lig", comp="7c8f1f6c-af86-4a06-89bd-f4aed659837b",
                          refs={"stake-slug": "46939776-konyaspor-eyupspor", "stake-betradar": "72723404"})

    groups = {
        "sabadell": {
            "proposal": "rq_47d90db7c4148a9e",
            "canon": ("CE Sabadell", "UD Las Palmas", "LALIGA HYPERMOTION"),
            "approved": sabadell_approved,
            "rotated_monaco": sabadell_rotated_monaco,
            "extra": [],
        },
        "kasimpasa": {
            "proposal": "rq_cc0d7f018eb4373d",
            "canon": ("Kasımpaşa A.Ş.", "Fenerbahçe A.Ş.", "Trendyol Süper Lig"),
            "approved": kasimpasa_approved,
            "rotated_monaco": kasimpasa_rotated_monaco,
            "extra": [],
        },
        "st_pauli": {
            "proposal": "rq_e18c593cc8c9a4ff",
            "canon": ("FC St. Pauli", "Hertha BSC", "2. Bundesliga"),
            "approved": st_pauli_approved,
            "rotated_monaco": st_pauli_rotated_monaco,
            "extra": [st_pauli_stake],
        },
        "wolfsburg": {
            "proposal": "rq_cf3d770a760db002",
            "canon": ("VfL Wolfsburg", "DSC Arminia Bielefeld", "2. Bundesliga"),
            "approved": wolfsburg_approved,
            "rotated_monaco": wolfsburg_rotated_monaco,
            "extra": [wolfsburg_stake],
        },
        "konyaspor": {
            "proposal": "rq_accba9f29905fad1",
            "canon": ("Tümosan Konyaspor", "Eyüpspor", "Trendyol Süper Lig"),
            "approved": konyaspor_approved,
            "rotated_monaco": konyaspor_rotated_monaco,
            "extra": [konyaspor_stake],
        },
    }
    return groups


@contextmanager
def _registry(groups_subset: dict, *, extra_entries: list[dict] = (), denied: list[str] = (), now: float = NOW):
    entries: list[dict] = []
    seen_general: set[tuple] = set()
    for g in groups_subset.values():
        ch, ca, cc = g["canon"]
        for r in _tips_general(g["approved"]["TipsportSK"], ch, ca, cc):
            key = (r["kind"], r["bookmaker"], r["source"], r["sport"], r["native"])
            if key not in seen_general:
                seen_general.add(key)
                entries.append(r)
        for ev in g["approved"].values():
            entries.extend(_fx_entries(ev, ch, ca, cc, g["proposal"]))
    entries.extend(extra_entries)
    with tempfile.TemporaryDirectory(prefix="r13-fragility-") as td:
        path = Path(td) / "registry.sqlite3"
        store = MatchStore(path=str(path))
        try:
            for pair_key in denied:
                store.add_override("pair", pair_key, "different", author="test", reason="adversarial")
        finally:
            store.close()
        import_verified_bindings(path, entries, author="test")
        yield evidence_snapshot(path=path, now=now), path


def _resolve(events: list[Event], snap, *, spelling: bool = True):
    by_book: dict[str, list[Event]] = defaultdict(list)
    for ev in events:
        by_book[ev.identity_source[0]].append(ev)
    res = matcher.resolve_verified(list(by_book.values()), evidence=snap, spelling=spelling, anchor_bridge=False)
    for g in res.confirmed:
        if g.identity_proof is not None:
            assert g.identity_proof.anchor_bridge is False, "anchor_bridge must stay strictly OFF"
    return res


def _verified_groups(res, snap) -> list[tuple[str, ...]]:
    out = []
    for g in res.confirmed:
        if g.identity_proof is not None and len(g.members) >= 2:
            assert matcher.verify_event_group(g, snap), g.members
            out.append(tuple(sorted(g.members)))
    return sorted(out)


def _tips_group(res, tips_id: str) -> Event | None:
    for g in res.confirmed:
        if tips_id in g.members:
            return g
    return None


def test_r13_sabadell_offline_synottip_keeps_verified_subset() -> None:
    ds = _r13_dataset()
    sab = ds["sabadell"]
    with _registry({"sabadell": sab}) as (snap, _):
        all7 = list(sab["approved"].values())
        res_all = _resolve(all7, snap)
        assert _verified_groups(res_all, snap) == [tuple(sorted(e.id for e in all7))]

        # Drop SYNOTtip (offline) -> untouched 6-member subset MUST stay verified.
        no_syno = [e for b, e in sab["approved"].items() if b != "Synottip"]
        res_6 = _resolve(no_syno, snap)
        assert _verified_groups(res_6, snap) == [tuple(sorted(e.id for e in no_syno))]
        g6 = _tips_group(res_6, "TipsportSK:8325360")
        assert g6 is not None and g6.identity_proof is not None and g6.identity_proof.fixture_scoped
        assert matcher.verify_event_group(g6, snap)
        assert matcher.cohort_compatible(g6, snap, no_syno)

        # Drop SYNOTtip + MonacoBet + Stake -> untouched 4-member subset (Tipsport+Fortuna+Nike+Tipos) stays verified.
        core4 = [sab["approved"][b] for b in ("TipsportSK", "FortunaSK", "NikeSK", "Tipos")]
        res_4 = _resolve(core4, snap)
        assert _verified_groups(res_4, snap) == [tuple(sorted(e.id for e in core4))]
        g4 = _tips_group(res_4, "TipsportSK:8325360")
        assert g4 is not None and matcher.verify_event_group(g4, snap)
        assert matcher.cohort_compatible(g4, snap, core4)

        # Minimal 2-member subset (Tipsport + Fortuna) stays verified.
        pair2 = [sab["approved"]["TipsportSK"], sab["approved"]["FortunaSK"]]
        res_2 = _resolve(pair2, snap)
        assert _verified_groups(res_2, snap) == [tuple(sorted(e.id for e in pair2))]

        # Singleton Tipsport alone NEVER verifies.
        res_1 = _resolve([sab["approved"]["TipsportSK"]], snap)
        assert _verified_groups(res_1, snap) == []


def test_r13_sabadell_rotated_monacobet_id_demoted_not_absorbed() -> None:
    ds = _r13_dataset()
    sab = ds["sabadell"]
    with _registry({"sabadell": sab}) as (snap, _):
        untouched = [e for b, e in sab["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        rotated = sab["rotated_monaco"]  # MonacoBetSK:513807387 (replaced 513805815)
        r13_evs = untouched + [rotated]

        res = _resolve(r13_evs, snap)
        want = tuple(sorted(e.id for e in untouched))
        assert _verified_groups(res, snap) == [want], _verified_groups(res, snap)

        # Rotated MonacoBet ID must stay singleton (unverified) — NEVER silently absorbed.
        rot_grp = next(g for g in res.confirmed if rotated.id in g.members)
        assert rot_grp.members == [rotated.id]
        assert rot_grp.identity_proof is None

        # Verify & cohort_compatible hold even with rotated MonacoBet present as candidate.
        g = _tips_group(res, "TipsportSK:8325360")
        assert g is not None and g.identity_proof is not None and g.identity_proof.fixture_scoped
        assert matcher.verify_event_group(g, snap)
        assert matcher.cohort_compatible(g, snap, r13_evs)

        # Forging rotated MonacoBet into proof must fail verify_event_group.
        rot_sig = identity.fixture_evidence(rotated, snap, fixture_proof=True)
        assert rot_sig is not None
        forged = matcher._copy(g)
        forged.members = sorted(g.members + [rotated.id])
        forged.orient[rotated.id] = "same"
        forged.identity_proof = replace(
            g.identity_proof,
            native={**g.identity_proof.native, rotated.id: rotated},
            signatures={**g.identity_proof.signatures, rotated.id: rot_sig},
        )
        assert not matcher.verify_event_group(forged, snap)

        # spelling=False must remain strictly fail-closed when anchor outsider is present.
        res_strict = _resolve(r13_evs, snap, spelling=False)
        assert _verified_groups(res_strict, snap) == []
        assert not matcher.cohort_compatible(g, snap, r13_evs, spelling=False)


def test_r13_kasimpasa_offline_and_rotated_monacobet_demoted() -> None:
    ds = _r13_dataset()
    kas = ds["kasimpasa"]
    with _registry({"kasimpasa": kas}) as (snap, _):
        # Offline SYNOTtip only (original MonacoBet 513805796 still present).
        no_syno = [e for b, e in kas["approved"].items() if b != "Synottip"]
        res_6 = _resolve(no_syno, snap)
        assert _verified_groups(res_6, snap) == [tuple(sorted(e.id for e in no_syno))]

        # R13 state: SYNOTtip offline AND MonacoBet rotated 513805796 -> 513807325.
        # Pass 1 places Fortuna+Nike+Tipos+MonacoBet:513807325 in one legacy group;
        # rotated MonacoBet MUST be cleanly demoted to singleton while the untouched
        # approved 5-member subset stays verified.
        untouched = [e for b, e in kas["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        rotated = kas["rotated_monaco"]  # MonacoBetSK:513807325
        r13_evs = untouched + [rotated]

        res = _resolve(r13_evs, snap)
        want = tuple(sorted(e.id for e in untouched))
        assert _verified_groups(res, snap) == [want], _verified_groups(res, snap)

        rot_grp = next(g for g in res.confirmed if rotated.id in g.members)
        assert rot_grp.members == [rotated.id]
        assert rot_grp.identity_proof is None

        g = _tips_group(res, "TipsportSK:8388737")
        assert g is not None and g.identity_proof is not None and g.identity_proof.fixture_scoped
        assert matcher.verify_event_group(g, snap)
        assert matcher.cohort_compatible(g, snap, r13_evs)

        # Partition completeness: every event appears exactly once.
        assert sorted(m for ev in res.confirmed for m in ev.members) == sorted(e.id for e in r13_evs)


def test_r13_st_pauli_subset_vs_unapproved_stake_legacy_preservation() -> None:
    ds = _r13_dataset()
    stp = ds["st_pauli"]
    with _registry({"st_pauli": stp}) as (snap, _):
        untouched = [e for b, e in stp["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        rotated = stp["rotated_monaco"]  # MonacoBetSK:513807370
        # Without unapproved Stake: SYNOTtip offline + rotated MonacoBet -> untouched 4-set stays verified.
        evs_no_stake = untouched + [rotated]
        res = _resolve(evs_no_stake, snap)
        want = tuple(sorted(e.id for e in untouched))
        assert _verified_groups(res, snap) == [want], _verified_groups(res, snap)
        rot_grp = next(g for g in res.confirmed if rotated.id in g.members)
        assert rot_grp.members == [rotated.id] and rot_grp.identity_proof is None
        g = _tips_group(res, "TipsportSK:8290483")
        assert g is not None and matcher.cohort_compatible(g, snap, evs_no_stake)

        # With unapproved Stake forming verified legacy pair (Stake, Tipos):
        # NEVER evict unapproved Stake from its verified legacy group, NEVER absorb Stake into Tipsport.
        evs_with_stake = evs_no_stake + stp["extra"]
        res_stake = _resolve(evs_with_stake, snap)
        assert _verified_groups(res_stake, snap) == [
            ("Stake:402416f9-c08f-4bb9-8b47-00df2b4d5fc3", "Tipos:3034694")
        ], _verified_groups(res_stake, snap)
        tg = _tips_group(res_stake, "TipsportSK:8290483")
        assert tg is not None and tg.identity_proof is None and tg.members == ["TipsportSK:8290483"]
        # Post-scan arrival of unapproved Stake forming legacy pair with Tipos must also fail cohort_compatible.
        assert not matcher.cohort_compatible(g, snap, evs_with_stake)


def test_r13_wolfsburg_and_konyaspor_dual_group_conflicts_fail_closed() -> None:
    ds = _r13_dataset()
    # 1) Wolfsburg isolated: Pass 1 produces 2 legacy groups (Nike+Tipos) AND (MonacoBet:513807372+Stake)
    wolf = ds["wolfsburg"]
    with _registry({"wolfsburg": wolf}) as (snap, _):
        untouched = [e for b, e in wolf["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        r13_wolf = untouched + [wolf["rotated_monaco"]] + wolf["extra"]
        res_w = _resolve(r13_wolf, snap)
        wg = _tips_group(res_w, "TipsportSK:8290484")
        assert wg is not None and wg.identity_proof is None and wg.members == ["TipsportSK:8290484"]
        # Both legacy groups remain intact, zero cross-absorption.
        assert _verified_groups(res_w, snap) == [
            ("MonacoBetSK:513807372", "Stake:72a676e6-5fc5-4a31-a286-4c4f0f8009b2"),
            ("NikeSK:1016976197", "Tipos:3034696"),
        ]
        # Post-scan dual-group conflict: if group was verified before MonacoBet arrived,
        # cohort_compatible MUST fail closed once MonacoBet arrives and forms the 2nd legacy group.
        pre_monaco = untouched + wolf["extra"]
        res_pre = _resolve(pre_monaco, snap)
        g_pre = _tips_group(res_pre, "TipsportSK:8290484")
        assert g_pre is not None and g_pre.identity_proof is not None and g_pre.identity_proof.fixture_scoped
        assert matcher.cohort_compatible(g_pre, snap, pre_monaco)
        assert not matcher.cohort_compatible(g_pre, snap, r13_wolf)

    # 2) Konyaspor isolated: Pass 1 produces 2 legacy groups (Nike+Tipos) AND (Fortuna+MonacoBet+Stake)
    kon = ds["konyaspor"]
    with _registry({"konyaspor": kon}) as (snap, _):
        untouched = [e for b, e in kon["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        r13_kon = untouched + [kon["rotated_monaco"]] + kon["extra"]
        res_k = _resolve(r13_kon, snap)
        kg = _tips_group(res_k, "TipsportSK:8388738")
        assert kg is not None and kg.identity_proof is None and kg.members == ["TipsportSK:8388738"]
        assert _verified_groups(res_k, snap) == [
            ("FortunaSK:ufo:mtch:1yo-008", "MonacoBetSK:513807367", "Stake:863e78aa-9cd3-4f53-8f19-b0f0c1cf6919"),
            ("NikeSK:1017015006", "Tipos:3034693"),
        ]

    # 3) Combined 30-event R13 snapshot across all 5 matches simultaneously!
    with _registry(ds) as (snap, _):
        all30: list[Event] = []
        for g in ds.values():
            all30.extend(e for b, e in g["approved"].items() if b not in ("Synottip", "MonacoBetSK"))
            all30.append(g["rotated_monaco"])
            all30.extend(g["extra"])
        assert len(all30) == 30
        res30 = _resolve(all30, snap)
        assert sorted(m for ev in res30.confirmed for m in ev.members) == sorted(e.id for e in all30)

        verified_tips = sorted(
            m for g in res30.confirmed
            if g.identity_proof is not None and len(g.members) >= 2 and matcher.verify_event_group(g, snap)
            for m in g.members if m.startswith("TipsportSK:")
        )
        assert verified_tips == ["TipsportSK:8325360", "TipsportSK:8388737"], verified_tips

        # Every rotated MonacoBet ID must remain unverified / NOT absorbed into any Tipsport group.
        for g in res30.confirmed:
            if any(m.startswith("TipsportSK:") for m in g.members):
                assert not any(m.startswith("MonacoBetSK:") for m in g.members), g.members


def test_r13_adversarial_mismatches_and_conflicts_fail_closed() -> None:
    ds = _r13_dataset()
    sab = ds["sabadell"]
    untouched = [e for b, e in sab["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
    rotated = sab["rotated_monaco"]

    with _registry({"sabadell": sab}) as (snap, _):
        base_group = _tips_group(_resolve(untouched, snap), "TipsportSK:8325360")
        assert base_group is not None and base_group.identity_proof is not None

        # 1) Kickoff mismatch (+60s) on rotated MonacoBet sharing anchor -> FAIL CLOSED.
        bad_kickoff = replace(rotated, start=datetime.fromtimestamp(T_SABADELL + 60.0, tz=timezone.utc))
        assert _verified_groups(_resolve(untouched + [bad_kickoff], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [bad_kickoff])

        # 2) Participant mismatch (unrelated clubs, including 2-char short names) on shared anchor -> FAIL CLOSED.
        bad_teams = replace(rotated, home="Real Madrid", away="FC Barcelona")
        assert _verified_groups(_resolve(untouched + [bad_teams], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [bad_teams])
        short_teams = replace(rotated, home="XX", away="YY")
        assert _verified_groups(_resolve(untouched + [short_teams], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [short_teams])

        # 3) Squad class mismatch (U21 / Women) on shared anchor -> FAIL CLOSED.
        bad_u21 = replace(rotated, home="Sabadell U21", away="Las Palmas U21")
        assert _verified_groups(_resolve(untouched + [bad_u21], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [bad_u21])

        bad_women = replace(rotated, home="Sabadell W", away="Las Palmas W")
        assert _verified_groups(_resolve(untouched + [bad_women], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [bad_women])

        # 4) Competing second fixture of SAME bookmaker (two rotated MonacoBet IDs on same anchor) -> FAIL CLOSED.
        rot2 = replace(rotated, id="MonacoBetSK:513807999")
        assert _verified_groups(_resolve(untouched + [rotated, rot2], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [rotated, rot2])

        # 5) Competing second fixture of an approved bookmaker (Fortuna) on same anchor -> FAIL CLOSED.
        fort2 = replace(sab["approved"]["FortunaSK"], id="FortunaSK:ufo:mtch:1yp-999")
        assert _verified_groups(_resolve(untouched + [fort2], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [fort2])

        # 6) Present approved member with drifted header (kickoff/teams/swap/refs) -> FAIL CLOSED.
        drifted_fort = replace(sab["approved"]["FortunaSK"], away="Las Palmas B")
        evs_drift = [e for e in untouched if e.id != drifted_fort.id] + [drifted_fort]
        assert _verified_groups(_resolve(evs_drift, snap), snap) == []

        # Approved member Synottip:3963088 present with exact matching header passes cohort_compatible,
        # whereas present with drifted header (even with empty refs!) -> FAIL CLOSED.
        assert matcher.cohort_compatible(base_group, snap, untouched + [sab["approved"]["Synottip"]])
        drifted_syno = replace(sab["approved"]["Synottip"], home="Wrong Club", refs={})
        assert _verified_groups(_resolve(untouched + [drifted_syno], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [drifted_syno])

        # Unapproved bookmaker with general participant bindings matching canonical instance -> FAIL CLOSED
        # in both resolve_verified and cohort_compatible!
        ext_book = _ev("ExternalBook", "ext1", "Ext Sabadell", "Ext Las Palmas", T_SABADELL,
                       league="Spain 2", comp="E2")
        ext_rows = [
            _entry("participant", "ExternalBook", "prematch", "soccer", "ext sabadell", "CE Sabadell"),
            _entry("participant", "ExternalBook", "prematch", "soccer", "ext las palmas", "UD Las Palmas"),
        ]
        with _registry({"sabadell": sab}, extra_entries=ext_rows) as (ext_snap, _):
            assert _verified_groups(_resolve(untouched + [ext_book], ext_snap), ext_snap) == []
            assert not matcher.cohort_compatible(base_group, ext_snap, untouched + [ext_book])

        # 7) Tipsport missing participant_ids (R12 overview-only) -> FAIL CLOSED.
        no_pids = replace(sab["approved"]["TipsportSK"], participant_ids=None)
        evs_nopid = [e for e in untouched if e.id != no_pids.id] + [no_pids]
        assert _verified_groups(_resolve(evs_nopid, snap), snap) == []

        # 8) Conflicting secondary external ref on rotated MonacoBet -> FAIL CLOSED.
        bad_ref = replace(rotated, refs={"sportradar": "72477708", "stake-slug": "wrong-slug"})
        assert _verified_groups(_resolve(untouched + [bad_ref], snap), snap) == []
        assert not matcher.cohort_compatible(base_group, snap, untouched + [bad_ref])

    # 9) Competition mismatch via registry binding on rotated MonacoBet -> FAIL CLOSED.
    comp_conflict = [_entry("competition", "MonacoBetSK", "prematch", "soccer", "2529486", "OTHER LEAGUE")]
    with _registry({"sabadell": sab}, extra_entries=comp_conflict) as (snap, _):
        assert _verified_groups(_resolve(untouched + [rotated], snap), snap) == []

    # 10) Conflicting mapped participant on rotated MonacoBet -> FAIL CLOSED.
    part_conflict = [_entry("participant", "MonacoBetSK", "prematch", "soccer", "sabadell", "Real Betis")]
    with _registry({"sabadell": sab}, extra_entries=part_conflict) as (snap, _):
        assert _verified_groups(_resolve(untouched + [rotated], snap), snap) == []

    # 11) All approved peers mapped via general participant bindings + rogue unmapped outsider -> STILL FAIL CLOSED.
    gen_bindings = [
        _entry("participant", "FortunaSK", "prematch", "soccer", "ce sabadell", "CE Sabadell"),
        _entry("participant", "FortunaSK", "prematch", "soccer", "las palmas", "UD Las Palmas"),
        _entry("participant", "NikeSK", "prematch", "soccer", "sabadell", "CE Sabadell"),
        _entry("participant", "NikeSK", "prematch", "soccer", "ud las palmas", "UD Las Palmas"),
        _entry("participant", "Tipos", "prematch", "soccer", "ce sabadell fc", "CE Sabadell"),
        _entry("participant", "Tipos", "prematch", "soccer", "ud las palmas", "UD Las Palmas"),
        _entry("participant", "Stake", "prematch", "soccer", "ce sabadell fc", "CE Sabadell"),
        _entry("participant", "Stake", "prematch", "soccer", "las palmas", "UD Las Palmas"),
    ]
    with _registry({"sabadell": sab}, extra_entries=gen_bindings) as (snap, _):
        rogue = replace(rotated, home="Real Madrid", away="FC Barcelona")
        assert _verified_groups(_resolve(untouched + [rogue], snap), snap) == []

    # 12) Denied pair override between rotated MonacoBet and Fortuna -> FAIL CLOSED.
    pair_key = "|".join(sorted(("FortunaSK:ufo:mtch:1yp-015", rotated.id)))
    with _registry({"sabadell": sab}, denied=[pair_key]) as (snap, _):
        assert _verified_groups(_resolve(untouched + [rotated], snap), snap) == []

    # 13) Revoking Kasimpasa's old MonacoBet fxv1 removes rotated-ID demotion privilege!
    kas = ds["kasimpasa"]
    with _registry({"kasimpasa": kas}) as (snap, path):
        old_m = kas["approved"]["MonacoBetSK"]
        old_fx = _fx_entries(old_m, *kas["canon"], kas["proposal"])
        st = MatchStore(path=str(path))
        try:
            for row in old_fx:
                assert st.revoke_verified_binding(row["kind"], row["bookmaker"], row["source"],
                                                  row["sport"], row["native"], author="test")
        finally:
            st.close()
        revoked_snap = evidence_snapshot(path=path, now=NOW)
        kas_untouched = [e for b, e in kas["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
        kas_r13 = kas_untouched + [kas["rotated_monaco"]]
        # Because MonacoBet's approved fx was explicitly revoked, L1=(Fortuna,Nike,Tipos,MonacoBet:513807325)
        # must NOT be broken by rotated-ID demotion!
        res_rev = _resolve(kas_r13, revoked_snap)
        tg = _tips_group(res_rev, "TipsportSK:8388737")
        assert tg is not None and tg.identity_proof is None

    # 14) Post-kickoff expiry -> FAIL CLOSED.
    with _registry({"sabadell": sab}, now=T_SABADELL) as (expired_snap, _):
        assert _verified_groups(_resolve(untouched, expired_snap), expired_snap) == []

    # 15) 2-hop secondary anchor conflict on rotated outsider -> FAIL CLOSED identically in
    # resolve_verified, cohort_compatible, AND current_cohort (OddsStore)!
    ext_bindings = [
        _entry("external", "MonacoBetSK", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
        _entry("external", "EvilBook", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
    ]
    rot_2hop = replace(rotated, refs={"sportradar": "72477708", "ext-ns": "99"})
    evil_2hop = _ev("EvilBook", "e1", "Real Madrid", "FC Barcelona", T_SABADELL + 600.0,
                    league="La Liga", comp="E1", refs={"ext-ns": "99"})
    with _registry({"sabadell": sab}, extra_entries=ext_bindings) as (snap2, _):
        g_base = _tips_group(_resolve(untouched, snap2), "TipsportSK:8325360")
        assert g_base is not None and g_base.identity_proof is not None
        assert _verified_groups(_resolve(untouched + [rot_2hop, evil_2hop], snap2), snap2) == []
        assert not matcher.cohort_compatible(g_base, snap2, untouched + [rot_2hop, evil_2hop])
        # Also verify current_cohort fetches the 2-hop peer from OddsStore via collect(additional)!
        st2 = OddsStore(clock=lambda: NOW, identity_index=True)
        for ev in untouched + [rot_2hop, evil_2hop]:
            book, src = ev.identity_source
            assert st2.apply(Batch(book, src, "r13-2hop", 1, SNAPSHOT, NOW,
                                   Health(True, "connected", ttl=300.0),
                                   fixtures=(_fixture_with_h2h(ev, (2.6, 2.6, 2.6), NOW),))).status == APPLIED
        assert not matcher.current_cohort(g_base, snap2, NOW, st2.identity_candidates)
        # Same check when 2-hop peer has identity_conflict / sig is None (collides via `outside`):
        evil_conflict = replace(evil_2hop, identity_conflict=True)
        assert not matcher.cohort_compatible(g_base, snap2, untouched + [rot_2hop, evil_conflict])
        # Without evil peer, rot_2hop alone (no secondary conflict) keeps untouched subset verified.
        assert matcher.cohort_compatible(g_base, snap2, untouched + [rot_2hop])

    # 16) Hardening: EvidenceSnapshot.fixture_active_members must NOT combine active fx roles
    # across mismatched sources, sports, or fingerprints!
    from .match_store import EvidenceRecord, EvidenceSnapshot
    fx_a = _fx_entries(sab["approved"]["FortunaSK"], *sab["canon"], sab["proposal"])
    fx_b = _fx_entries(
        replace(sab["approved"]["FortunaSK"], refs={"sportradar": "99999999"}),
        *sab["canon"],
        sab["proposal"],
    )
    mixed_recs = (
        EvidenceRecord("participant", fx_a[0]["bookmaker"], "prematch", "soccer", fx_a[0]["native"],
                       fx_a[0]["canonical"], 1.0, fx_a[0]["provenance"], "test", NOW - 1, T_SABADELL, None, True),
        EvidenceRecord("participant", fx_a[1]["bookmaker"], "prematch", "soccer", fx_a[1]["native"],
                       fx_a[1]["canonical"], 1.0, fx_a[1]["provenance"], "test", NOW - 1, T_SABADELL, None, True),
        # comp role has DIFFERENT fingerprint (fx_b) -> must NOT complete the triplet!
        EvidenceRecord("competition", fx_b[2]["bookmaker"], "prematch", "soccer", fx_b[2]["native"],
                       fx_b[2]["canonical"], 1.0, fx_b[2]["provenance"], "test", NOW - 1, T_SABADELL, None, True),
    )
    mixed_snap = EvidenceSnapshot(NOW, True, mixed_recs, frozenset())
    lin_sab = (FILE_SHA, sab["proposal"])
    assert sab["approved"]["FortunaSK"].id not in mixed_snap.fixture_active_members.get(lin_sab, set())
    # Mismatched source on comp role -> also must NOT complete the triplet!
    mixed_src_recs = mixed_recs[:2] + (
        EvidenceRecord("competition", fx_a[2]["bookmaker"], "browser-prematch", "soccer", fx_a[2]["native"],
                       fx_a[2]["canonical"], 1.0, fx_a[2]["provenance"], "test", NOW - 1, T_SABADELL, None, True),
    )
    mixed_src_snap = EvidenceSnapshot(NOW, True, mixed_src_recs, frozenset())
    assert sab["approved"]["FortunaSK"].id not in mixed_src_snap.fixture_active_members.get(lin_sab, set())


def _fixture_with_h2h(ev: Event, prices: tuple[float, float, float], now: float) -> Fixture:
    book, _ = ev.identity_source
    fid = ev.id[len(book) + 1 :]
    sels = (
        Selection(f"{fid}_1", "1", prices[0], role="home"),
        Selection(f"{fid}_x", "X", prices[1], role="draw"),
        Selection(f"{fid}_2", "2", prices[2], role="away"),
    )
    mkt = Market(
        f"{fid}_h2h",
        "h2h",
        sels,
        type_id="h2h",
        semantics=Semantics(WINNER, 3, scope=REGULATION),
        confirmed_at=now - 2.0,
        max_age=300.0,
        observed_at=now - 2.0,
        transport="rest",
    )
    return Fixture(
        id=fid,
        name=f"{ev.home} - {ev.away}",
        sport_raw=ev.sport,
        confirmed_at=now - 2.0,
        max_age=300.0,
        markets=(mkt,),
        sport=ev.sport,
        competition=ev.league,
        competition_id=ev.competition_id,
        home=ev.home,
        away=ev.away,
        start=ev.start.timestamp(),
        live=False,
        status=OPEN,
        complete=True,
        declared_markets=1,
        observed_at=now - 2.0,
        refs=dict(ev.refs),
        participant_ids=ev.participant_ids,
    )


def test_r13_inspector_arb_and_overlap_end_to_end() -> None:
    ds = _r13_dataset()
    subset = {"sabadell": ds["sabadell"], "kasimpasa": ds["kasimpasa"], "wolfsburg": ds["wolfsburg"]}
    with _registry(subset) as (snap, _):
        store = OddsStore(clock=lambda: NOW, identity_index=True)
        # Prices: Tipsport offers high Home (3.5), Fortuna offers high Draw/Away (3.5/3.5) -> verified arb.
        # Rotated MonacoBet offers even higher Home (4.0) -> MUST stay provisional/diagnostic, NEVER verified.
        fixtures_by_book: dict[str, list[Fixture]] = defaultdict(list)
        for name in ("sabadell", "kasimpasa", "wolfsburg"):
            g = subset[name]
            for book, ev in g["approved"].items():
                if book in ("Synottip", "MonacoBetSK"):
                    continue
                prices = (3.5, 2.5, 2.5) if book == "TipsportSK" else (2.5, 3.5, 3.5) if book == "FortunaSK" else (2.6, 2.6, 2.6)
                fixtures_by_book[book].append(_fixture_with_h2h(ev, prices, NOW))
            fixtures_by_book["MonacoBetSK"].append(_fixture_with_h2h(g["rotated_monaco"], (4.0, 2.4, 2.4), NOW))
            for ex in g["extra"]:
                fixtures_by_book[ex.identity_source[0]].append(_fixture_with_h2h(ex, (2.6, 2.6, 2.6), NOW))

        for book, fxs in fixtures_by_book.items():
            src = "prematch-cdp" if book == "TipsportSK" else "prematch"
            assert store.apply(Batch(book, src, "r13-e2e", 1, SNAPSHOT, NOW,
                                     Health(True, "connected", ttl=300.0), fixtures=tuple(fxs))).status == APPLIED

        exports = []
        for book in sorted(fixtures_by_book):
            evs, rep = bridge.export(store, book, False, NOW)
            assert rep.fixtures and rep.events
            exports.append(evs)

        res = matcher.resolve_verified(exports, evidence=snap, spelling=True, anchor_bridge=False)
        sbs = arbitrage.find_surebets(res.confirmed, total_stake=100.0, min_profit=1.0,
                                      max_age_sec=300.0, round_to=1.0, now=NOW)
        tips_sbs = [sb for sb in sbs if any(l.bookmaker == "TipsportSK" for l in sb.legs)]
        assert len(tips_sbs) == 2, [(sb.event.members, [l.bookmaker for l in sb.legs]) for sb in tips_sbs]
        assert sorted(l.quote.ref for sb in tips_sbs for l in sb.legs if l.bookmaker == "TipsportSK") == [
            "8325360", "8388737"
        ]

        # Full publication.validate_current gate (authoritative_fixture + current_cohort).
        with patch("time.time", return_value=NOW):
            assert publication.validate_current(tips_sbs, snap, 300.0, store)
        for sb in tips_sbs:
            assert sb.identity_verified is True
            assert all(l.bookmaker != "MonacoBetSK" for l in sb.legs)

        # Inspector ArbSearch._block_reason check with spelling=True vs spelling=False.
        family = {b: b for b in fixtures_by_book}

        class _StubHub:
            def family(self, book):
                return {"family": family[book]}

            def current_fixture(self, book, src, fid, now, *, market_id=None):
                return store.authoritative_fixture(book, src, fid, now, market_id=market_id)

            def identity_candidates(self, *args, **kwargs):
                return store.identity_candidates(*args, **kwargs)

        dummy_search = object.__new__(ArbSearch)
        dummy_search.hub = _StubHub()
        for sb in tips_sbs:
            assert ArbSearch._block_reason(dummy_search, sb, snap, NOW, 300.0, family, spelling=True) is None
            assert ArbSearch._block_reason(dummy_search, sb, snap, NOW, 300.0, family, spelling=False) == "cohort_conflict"

        # Overlap export: untouched subsets are verified_*, rotated MonacoBet IDs are ONLY diagnostic_*.
        plan = confidence.candidates(exports, snap, res, family, NOW)
        nat = {ev.id: ev for evs in exports for ev in evs}
        diag_cands = []
        for members, pairs in plan.groups:
            evs = [nat[m] for m in members if m in nat]
            if len(evs) >= 2:
                sc = min((float(getattr(pr, "score", 0.0) or 0.0) for pr in pairs), default=0.0)
                diag_cands.append(type("_Diag", (), {"events": evs, "score": sc})())
        overlap = OverlapProducer(clock=lambda: NOW).build_and_publish(
            verified_events=res.confirmed, diagnostic_candidates=diag_cands, active_surebets=tips_sbs, now=NOW
        )
        books_out = overlap["books"]
        assert books_out["TipsportSK"]["8325360"]["identity_provenance"] in ("verified_anchor", "verified_registry")
        assert books_out["TipsportSK"]["8388737"]["identity_provenance"] in ("verified_anchor", "verified_registry")
        # Wolfsburg Tipsport must NOT be verified!
        wolf_entry = books_out.get("TipsportSK", {}).get("8290484")
        if wolf_entry is not None:
            assert wolf_entry["identity_provenance"] not in ("verified_anchor", "verified_registry"), wolf_entry
        # Rotated MonacoBet IDs for Sabadell & Kasimpasa must NEVER be verified_*!
        for rot_fid in ("513807387", "513807325"):
            m_entry = books_out.get("MonacoBetSK", {}).get(rot_fid)
            if m_entry is not None:
                assert m_entry["identity_provenance"] in ("diagnostic_candidate", "diagnostic_high"), m_entry


def _r18_competitors():
    """Public import: a foreign fx tombstone must not hide a competing legacy instance."""
    canon = ("alpha", "beta", "league")
    tips = _ev("TipsportSK", "t", "Alpha", "Beta", T_SABADELL, comp="a", pids=("h", "a"))
    fort = _ev("FortunaSK", "f", "Alpha", "Beta", T_SABADELL, refs={"sportradar": "123"})
    nike = _ev("NikeSK", "n", "Alpha", "Beta", T_SABADELL, refs={"nike-betradar": "123"})
    other = _ev("TipsportSK", "t2", "Alpha", "Delta", T_SABADELL, comp="b", pids=("g", "d"))
    peer = _ev("Tipos", "p", "Alpha", "Delta", T_SABADELL, comp="p")
    for mode, roles, dual in (
        ("revoke", (0, 1, 2), False), ("revoke", (0, 1, 2), True),
        ("quarantine", (0,), True), ("quarantine", (1,), True),
        ("quarantine", (2,), True), ("quarantine", (0, 1, 2), True),
        ("active", (), True), ("blocked", (0, 1, 2), True), ("observed", (0, 1, 2), True),
        ("anchor", (0, 1, 2), True), ("unrelated", (0, 1, 2), True),
    ):
        initial = [tips, fort]
        groups = {"a": dict(approved={"TipsportSK": tips, "FortunaSK": fort}, canon=canon, proposal="rq_a")}
        rival = replace(peer, refs={"sportradar": "123"}) if mode == "anchor" else peer
        # A foreign observed-only veto uses the same canonical pair, without
        # a second Tipsport fixture for that pair (forbidden at import).
        foreign = canon if mode == "observed" else ("gamma", "delta", "other")
        rows = _fx_entries(rival, *foreign, "rq_b")
        extra = []
        if mode != "observed":
            groups["b"] = dict(approved={"TipsportSK": other}, canon=foreign, proposal="rq_b")
        if dual:
            swapped = mode in ("quarantine", "unrelated")
            member = replace(nike, home="Beta", away="Alpha") if swapped else nike
            initial.append(member)
            sides = ("beta", "alpha", "league") if swapped else canon
            extra = _fx_entries(member, *sides, "rq_a")
        with _registry(groups, extra_entries=rows + extra) as (_, path):
            def disable(row):
                key = tuple(row[k] for k in ("kind", "bookmaker", "source", "sport", "native"))
                if mode == "quarantine":
                    result = quarantine_mapping(path, *key, reason="test", now=NOW)
                    assert result["revoked_bindings"]
                else:
                    revoked = revoke_verified_binding(path, *key, author="test")
                    assert revoked

            for idx in roles:
                disable(rows[idx])
            if mode not in ("unrelated", "observed", "anchor"):
                general = [_entry("participant", "Tipos", "prematch", "soccer", name, mapped)
                           for name, mapped in (("alpha", "alpha"), ("delta", "beta"))]
                if dual:
                    general.append(_entry("competition", "Tipos", "prematch", "soccer", "p", "league"))
                import_verified_bindings(path, general, author="test")
                if mode == "blocked":
                    disable(general[0])
            snap = evidence_snapshot(path, now=NOW)
            if dual and mode in ("revoke", "quarantine", "active"):
                assert _verified_groups(_resolve(initial + [rival], snap), snap) == [
                    ("FortunaSK:f", "NikeSK:n"), ("Tipos:p", "TipsportSK:t")]
            yield f"{mode}-{roles}-dual={dual}", snap, initial, [rival], mode == "unrelated"


def _r18_distinct_legacy():
    """Same mapped pair, different side bearing U21: only the outsider's legacy group collides."""
    tips = _ev("TipsportSK", "t", "Alpha U21", "Beta", T_SABADELL, comp="a", pids=("h", "a"))
    fort = _ev("FortunaSK", "f", "Alpha U21", "Beta", T_SABADELL, refs={"sportradar": "123"})
    nike = _ev("NikeSK", "n", "Alpha U21", "Beta", T_SABADELL, refs={"nike-betradar": "123"})
    outside = _ev("Synottip", "s", "Alpha", "Beta U21", T_SABADELL, comp="s", refs={"synottip-statistics": "123"})
    peer = _ev("Tipos", "p", "Alpha", "Beta U21", T_SABADELL, comp="p")
    other = _ev("TipsportSK", "t2", "Gamma", "Delta U21", T_SABADELL, comp="b", pids=("g", "d"))
    initial = [tips, fort, nike]
    groups = {"a": dict(approved={e.identity_source[0]: e for e in initial},
                        canon=("alpha", "beta", "league"), proposal="rq_a"),
              "b": dict(approved={"TipsportSK": other, "Tipos": peer},
                        canon=("gamma", "delta", "other"), proposal="rq_b")}
    with _registry(groups) as (_, path):
        for row in _fx_entries(peer, *groups["b"]["canon"], "rq_b"):
            revoked = revoke_verified_binding(path, row["kind"], "Tipos", "prematch", "soccer", row["native"],
                                              author="test")
            assert revoked
        import_verified_bindings(path, [
            _entry(kind, book, "prematch", "soccer", native, canonical)
            for book, comp in (("Synottip", "s"), ("Tipos", "p"))
            for kind, native, canonical in (("participant", "alpha", "alpha"),
                                            ("participant", "beta u21", "beta"),
                                            ("competition", comp, "league"))
        ], author="test")
        snap = evidence_snapshot(path, now=NOW)
        yield "single-legacy", snap, initial, [outside], True
        assert _verified_groups(_resolve(initial + [outside, peer], snap), snap) == [
            ("FortunaSK:f", "NikeSK:n"), ("Synottip:s", "Tipos:p")]
        yield "second-legacy", snap, initial, [outside, peer], False


def _r18_rotations():
    """Both outsiders share Fortuna's anchor. Unknown metadata contributes no constraint."""
    for sport, league, left, right, expected in (
        ("soccer", "", "Germany", "Sweden", False),
        ("soccer", "Germany Sweden", "Germany Finland", "Sweden Finland", False),
        ("soccer", "Germany Sweden", "Germany Finland", "Germany", True),
        ("soccer", "", "Sweden", "", True),
        ("soccer", "", "", "", True),
        ("esports", "", "CS2", "Dota 2", False),
        ("esports", "", "CS2", "Counter-Strike", True),
        ("esports", "", "CS2", "BLAST SLAM", True),
        ("esports", "CS2", "", "Dota 2", False),
    ):
        tips = _ev("TipsportSK", "t", "Alpha", "Beta", T_SABADELL, sport=sport, comp="a", pids=("h", "a"))
        fort = _ev("FortunaSK", "f", "Alpha", "Beta", T_SABADELL, sport=sport, league=league,
                   refs={"sportradar": "123"})
        nike = _ev("NikeSK", "n", "Alpha City", "Beta", T_SABADELL, sport=sport,
                   refs={"nike-betradar": "123"})
        peer = _ev("Tipos", "p", "Alpha", "Beta Town", T_SABADELL, sport=sport, refs={"sportradar": "123"})
        group = dict(approved={e.identity_source[0]: e for e in (tips, fort, nike, peer)},
                     canon=("alpha", "beta", "league"), proposal="rq_a")
        with _registry({"a": group}) as (snap, _):
            rotated = [replace(nike, id="NikeSK:n2", league=left), replace(peer, id="Tipos:p2", league=right)]
            yield f"{sport}-{league}-{left}-{right}", snap, [tips, fort], rotated, expected


def _r18_late_anchors(*, chain_length=0):
    """Nike adds 456 to the proof; only the direct outsider knows both 456 and 99."""
    tips = _ev("TipsportSK", "t", "Alpha", "Beta", T_SABADELL, comp="a", pids=("h", "a"))
    fort = _ev("FortunaSK", "f", "Alpha", "Beta", T_SABADELL, refs={"sportradar": "123"})
    group = dict(approved={"TipsportSK": tips, "FortunaSK": fort}, canon=("alpha", "beta", "league"),
                 proposal="rq_a")
    outsider = _ev("Synottip", "s", "Alpha Town", "Beta City", T_SABADELL, refs={"ext-a": "456", "ext-b": "99"})
    peer = _ev("Tipos", "p", "Alpha East", "Beta West", T_SABADELL, refs={"ext-b": "99"})
    bindings = [_entry("external", book, "prematch", "soccer", key, canonical)
                for key, canonical, books in (("ext-a:456", "a", ("NikeSK", "Synottip")),
                                               ("ext-b:99", "b", ("Synottip", "Tipos")))
                for book in books]
    bindings.append(_entry("external", "Tipos", "parallel", "soccer", "ext-b:99", "b"))
    if chain_length:
        # All rows are in the initial name bucket. An arbitrarily long tail
        # must neither extend the read set nor veto the approved subset.
        chain = []
        for i in range(chain_length):
            book = f"Peer{i}"
            refs = {"left": f"edge{i}", "right": f"edge{(i + 1) % chain_length}"}
            if i == 0:
                refs["ext-b"] = "99"
            for ns, val in refs.items():
                bindings.append(_entry("external", book, "prematch", "soccer", f"{ns}:{val}",
                                       "b" if ns == "ext-b" else val))
            chain.append(_ev(book, "p", "Alpha", f"Beta North {i}", T_SABADELL, refs=refs))
    for home, away in (("Alpha", "Beta"), ("Beta", "Alpha")):
        nike = _ev("NikeSK", "n", home, away, T_SABADELL, refs={"nike-betradar": "123", "ext-a": "456"})
        rows = bindings + _fx_entries(nike, home.lower(), away.lower(), "league", "rq_a")
        with _registry({"a": group}, extra_entries=rows) as (snap, _):
            if chain_length:
                head = [nike, replace(outsider, home="Alpha")]
                end = replace(chain[-1], refs={"left": chain[-1].refs["left"]})
                yield "chain", snap, [tips, fort], [*head, *chain[:-1], end], True
                yield "cycle", snap, [tips, fort], [*head, *chain], True
                continue
            short = replace(peer, home="XX", away="YY")
            dual = replace(peer, home=outsider.home, away=outsider.away)
            assert _verified_groups(_resolve([tips, fort, nike, outsider, dual], snap), snap) == [
                ("FortunaSK:f", "NikeSK:n"), ("Synottip:s", "Tipos:p")]
            for label, peers, expected in (
                ("short", [short], False), ("dual", [dual], False), ("alone", [], True),
                ("compatible", [peer], True), ("unrelated", [replace(short, refs={"other": "99"})], True),
                ("duplicate", [peer, replace(peer, identity_source=("Tipos", "parallel"))], False),
            ):
                yield f"late-{home}-{label}", snap, [tips, fort], [nike, outsider, *peers], expected


def _r18_recheck(snap, initial, order, *, queries=None, reverse=False):
    """Resolve and publish once, then keep the original proof and quotes across arrivals."""
    store = OddsStore(clock=lambda: NOW, identity_index=True)
    copies = Counter(ev.id for ev in order)

    def add(ev):
        book, source = ev.identity_source
        tips = book == "TipsportSK"
        prices = (2.5, 3.5, 2.5) if tips else (3.5, 2.5, 3.5)
        fx = _fixture_with_h2h(ev, prices, NOW)
        if ev.sport == "esports":
            market, = fx.markets
            home, _, away = market.selections
            sels = (replace(home, price=2.08 if tips else 1.86), replace(away, price=1.86 if tips else 2.08))
            fx = replace(fx, markets=(replace(market, selections=sels,
                                              semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE)),))
        applied = store.apply(Batch(book, source, "r18", 1, SNAPSHOT, NOW,
                                    Health(True, "connected", ttl=300), fixtures=(fx,)))
        assert applied.status == APPLIED
        if copies[ev.id] > 1:
            # Keep parallel streams distinct even when the quote export selects one.
            native = bridge.native_event(fx, book, source)
            assert native is not None
            return native
        exported, _ = bridge.export(store, book, False, NOW)
        native, = exported
        return native

    before = {ev.id for ev in initial}
    exported = {ev.id: add(ev) for ev in order if ev.id in before}
    group, = _resolve(list(exported.values()), snap).confirmed
    assert group.identity_proof.fixture_scoped and matcher.verify_event_group(group, snap)
    if "NikeSK:n" in before:
        assert group.orient["NikeSK:n"] == ("swapped" if exported["NikeSK:n"].home == "Beta" else "same")
    bet, = arbitrage.find_surebets([group], total_stake=100, min_profit=1, max_age_sec=300, round_to=1, now=NOW)
    with patch("time.time", return_value=NOW):
        accepted = publication.validate_current([bet], snap, 300, store)
        assert accepted and bet.identity_verified
        events = [exported[ev.id] if ev.id in before else add(ev) for ev in order]
        fresh = _resolve(events, snap)
        fx = [g for g in fresh.confirmed if g.identity_proof and g.identity_proof.fixture_scoped]
        members, orient = group.members, group.orient
        for ev in events:
            if ev.id == "NikeSK:n" and ev.id not in before:
                members = sorted([*members, ev.id])
                orient = {**orient, ev.id: "swapped" if ev.home == "Beta" else "same"}
        assert not fx or (len(fx) == 1 and fx[0].members == members and fx[0].orient == orient)
        cohort = matcher.cohort_compatible(group, snap, events)

        def lookup(sport, live, start, refs, now, **kwargs):
            if queries is not None:
                queries.append(set(refs))
            rows = store.identity_candidates(sport, live, start, refs, now, **kwargs)
            return sorted(rows, key=lambda row: (row[0], row[1], row[2].id), reverse=reverse)

        current = matcher.current_cohort(group, snap, NOW, lookup)
        published = publication.validate_current([bet], snap, 300, store)
        assert bet.identity_verified is published and (bet.identity_valid_until is not None) is published

        # Inspector's generator and Scanner's point reads share the same local snapshot.
        families = {book: book for book, _ in store.catalogue()}
        views = {book: tuple(store.sources(book, NOW)) for book in families}
        state = Snapshot(NOW, views, {key: ["local"] for key in store.catalogue()}, {}, {})
        hub = SimpleNamespace(
            family=lambda book: {"family": families[book]},
            current_fixture=store.authoritative_fixture,
            identity_candidates=lambda s, live, t, refs, now, **kw: state.candidates(s, live, t, refs, **kw),
        )
        why = ArbSearch._block_reason(SimpleNamespace(hub=hub), bet, snap, NOW, 300, families)
        assert why in (None, "cohort_conflict")
        assert bet.identity_verified is (why is None) and (bet.identity_valid_until is not None) is (why is None)
    return {"resolve": bool(fx), "cohort": cohort, "current": current, "publication": published, "inspector": why is None}


def _r18_cases():
    yield from _r18_competitors()
    yield from _r18_distinct_legacy()
    yield from _r18_rotations()
    yield from _r18_late_anchors()


def test_r18_recheck_after_arrival():
    for label, snap, initial, arriving, expected in _r18_cases():
        results = _r18_recheck(snap, initial, initial + arriving)
        assert all(value is expected for value in results.values()), (label, results)


def test_r18_anchor_budget():
    for _, snap, initial, arriving, _ in _r18_late_anchors(chain_length=128):
        for reverse in (False, True):
            queries = []
            results = _r18_recheck(snap, initial, initial + arriving, queries=queries, reverse=reverse)
            assert all(results.values()), results
            assert 1 <= len(queries) <= 3 and sum(map(len, queries)) == 3
            assert set.union(*queries) == {"123", "456", "99"}


def test_r18_incomplete_secondary():
    for label, snap, initial, arriving, _ in _r18_late_anchors():
        if not label.endswith("-alone"):
            continue
        group, = _resolve(initial, snap).confirmed
        store = OddsStore(clock=lambda: NOW, identity_index=True)

        def apply(ev, *, incomplete=False):
            book, source = ev.identity_source
            fx = _fixture_with_h2h(ev, (2.6, 2.6, 2.6), NOW)
            if incomplete:
                fx = replace(fx, start=None, refs={}, identity_extra_refs=(("soccer", "ext-b", "99"),))
            assert store.apply(Batch(book, source, "r18", 1, SNAPSHOT, NOW, Health(True, "connected", ttl=300),
                                     fixtures=(fx,))).status == APPLIED

        for ev in [initial[0], *arriving]:
            apply(ev)

        def changing_lookup(*args, **kwargs):
            rows = store.identity_candidates(*args, **kwargs)
            if "123" in args[3]:
                apply(initial[1])  # A proof member absent from the initial native-ID read.
            return rows

        assert not matcher.current_cohort(group, snap, NOW, changing_lookup)
        assert matcher.current_cohort(group, snap, NOW, store.identity_candidates)
        assert not matcher.current_cohort(group, snap, NOW, store.identity_candidates, spelling=False)
        apply(_ev("Tipos", "p", "XX", "YY", T_SABADELL), incomplete=True)
        assert not matcher.current_cohort(group, snap, NOW, store.identity_candidates)


def run() -> None:
    test_r13_sabadell_offline_synottip_keeps_verified_subset()
    test_r13_sabadell_rotated_monacobet_id_demoted_not_absorbed()
    test_r13_kasimpasa_offline_and_rotated_monacobet_demoted()
    test_r13_st_pauli_subset_vs_unapproved_stake_legacy_preservation()
    test_r13_wolfsburg_and_konyaspor_dual_group_conflicts_fail_closed()
    test_r13_adversarial_mismatches_and_conflicts_fail_closed()
    test_r13_inspector_arb_and_overlap_end_to_end()
    test_r18_recheck_after_arrival()
    test_r18_anchor_budget()
    test_r18_incomplete_secondary()
    print("r13 fragility tests: offline subset, rotated ID demotion, dual-group HOLD, mismatches, inspector e2e OK")


if __name__ == "__main__":
    run()
