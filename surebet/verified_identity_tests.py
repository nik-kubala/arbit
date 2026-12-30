"""Nezávislý gold korpus a regresie overenej identity (aktívna cesta resolve_verified).

Gold sa neodvodzuje z matchera, rozhodnutí ani z produkčných normalizérov: každý zápas
má ručne označenú inštanciu (natívne ID) a zoznam očakávaných skupín. Diagnostické
`decisions` sa čítajú len ako počítadlo neistoty, nikdy ako pravda.

Incident 28. 11. 2026: štyri normalizované produkčné zápasy (FortunaSK + NikeSK) sú v
`fixtures/verified_identity/incident_20261128_replay.json` – bajtová kópia pôvodného
dôkazu z /Users/nkubala/Projekty/surebet-scanner-evidence/nike-arbitrage-identity-20261128
(sha256 3ec1dc47e2e07156d4acc4afd718a6a2ab392ffc90197ae256b70d41f44a4db7). Replay ide
cez skutočný ingestion Store -> bridge (žiadne knihy, žiadna sieť), takže natívne ID,
ceny a pôvod kurzov sú tie z incidentu. Legacy `merge_sources` sa na tom istom vstupe
meria ako historický baseline (smie krížiť zápasy), nová cesta nesmie.

Metriky (TP/FP/FN, ambiguous, opportunities coverage) tlačí `run()`; benchmark je
samostatný `python -m surebet.verified_identity_bench`, aby plná sada ostala rýchla.
"""
from __future__ import annotations

import json
import random
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import combinations, permutations, product
from pathlib import Path

from . import arbitrage, identity, matcher
from .incremental_match import MatchMemo, resolution_view
from .ingestion.contract import from_json
from .ingestion.store import OddsStore
from .ingestion import bridge
from .match_store import EvidenceSnapshot, MatchStore, evidence_snapshot
from .models import Event, Quote

FIXTURE = Path(__file__).with_name("fixtures") / "verified_identity" / "incident_20261128_replay.json"
FIXTURE_SHA256 = "3ec1dc47e2e07156d4acc4afd718a6a2ab392ffc90197ae256b70d41f44a4db7"
STALE = 1795878000.0 + 600          # incident štart 16:00; kurzy potvrdené pred ním


def _exact(name: str) -> str:
    """Gold normalizácia len na presnú zhodu mien (NFC, malé, medzery); nie matcherov skóre."""
    return " ".join(unicodedata.normalize("NFC", name).lower().split())


# ---------------------------------------------------------------- gold corpus

@dataclass(frozen=True)
class Native:
    """Jeden natívny zápas. `instance` = ručne overená realita (nie matcherov výstup)."""
    book: str
    fixture: str
    home: str
    away: str
    start: float | None
    instance: str | None
    side_keys: tuple[str, str] | None = None      # kanonické strany, ak sú mená premapované
    sport: str = "soccer"
    league: str = ""
    competition_id: str = ""
    refs: tuple[tuple[str, str], ...] = ()
    live: bool = False
    source: str | None = "prematch"               # None = chýbajúci identity_source
    score: str | None = None
    quotes: tuple[tuple[str, str, str, float], ...] = ()   # (trh, výber, rola, kurz)
    participant_ids: tuple[str | None, str | None] | None = None   # v poradí strán hlavičky

    @property
    def id(self) -> str:
        return f"{self.book}:{self.fixture}"

    def keys(self) -> tuple[str, str]:
        return self.side_keys or (_exact(self.home), _exact(self.away))


@dataclass(frozen=True)
class Binding:
    kind: str
    book: str
    source: str
    sport: str
    native: str
    canonical: str


@dataclass(frozen=True)
class Case:
    name: str
    natives: tuple[Native, ...]
    bindings: tuple[Binding, ...] = ()
    denied: tuple[str, ...] = ()                  # pair_key '|'.join(sorted(ids))
    expect_groups: tuple[tuple[str, ...], ...] = ()
    expect_ambiguous: bool = False                # cross-book kandidát ostane len v diagnostike

    def __post_init__(self):
        ids = [n.id for n in self.natives]
        assert len(ids) == len(set(ids)), self.name
        for group in self.expect_groups:
            members = set(group)
            assert len(members) == len(group) and members <= set(ids), self.name
            assert len({n.book for n in self.natives if n.id in members}) == len(group), self.name


def _event(n: Native, now: float = STALE) -> Event:
    ev = Event(
        id=n.id, sport=n.sport, league=n.league, home=n.home, away=n.away,
        start=datetime.fromtimestamp(n.start, tz=timezone.utc) if n.start is not None else None,
        live=n.live, competition_id=n.competition_id, start_real=n.start is not None,
        refs=dict(n.refs), score=n.score, participant_ids=n.participant_ids,
        identity_source=(n.book, n.source) if n.source is not None and n.book else None)
    for market, outcome, role, price in n.quotes:
        ev.add_quote(market, outcome, Quote(n.book, price, ref=n.fixture, updated=now - 5,
                                            expires=now + 600, trace=f"{n.source}|m|{outcome}"))
    return ev


def _groups(resolution) -> dict[str, tuple[str, ...]]:
    return {ev.canonical_id: tuple(sorted(ev.members)) for ev in resolution.confirmed
            if len(ev.members) >= 2}


def _pairs(groups) -> frozenset[tuple[str, str]]:
    return frozenset(p for ids in groups for p in combinations(sorted(ids), 2))


def _expected_orientation(case: Case, group: tuple[str, ...]) -> dict[str, str]:
    by_id = {n.id: n for n in case.natives}
    founder = by_id[min(group)]
    hf, af = founder.keys()
    out = {}
    for mid in group:
        h, a = by_id[mid].keys()
        if (h, a) == (hf, af):
            out[mid] = "same"
        elif (h, a) == (af, hf):
            out[mid] = "swapped"
        else:
            raise AssertionError(f"{case.name}: {mid} nemá presnú ani prehodenú stranu voči {founder.id}")
    return out


def _truth_pairs(case: Case) -> frozenset[tuple[str, str]]:
    return _pairs([tuple(sorted(n.id for n in case.natives if n.instance == inst))
                   for inst in {n.instance for n in case.natives if n.instance}])


def score(case: Case, resolution) -> dict:
    """TP/FP/FN len na dvojiciach natívnych ID; diagnostics (decisions) nie sú pravda."""
    predicted = _groups(resolution)
    want = _pairs(case.expect_groups)
    got = _pairs(predicted.values())
    truth = _truth_pairs(case)
    orientation = {}
    for group in predicted.values():
        for mid, rel in _expected_orientation(case, group).items():
            orientation[mid] = rel
    return {
        "name": case.name,
        "tp": len(got & truth), "fp": len(got - truth), "fn": len(truth - got),
        "fn_expected": len(want - got), "deliberate": len(truth - want),
        "unexpected": got - want, "missing": want - got,
        "ambiguous": sum(1 for d in resolution.decisions if d.get("outcome") == "ambiguous"),
        "provisional": len(resolution.provisional),
        "groups": predicted, "orientation": orientation,
    }


def _check(case: Case, resolution) -> dict:
    metrics = score(case, resolution)
    assert not metrics["fp"], f"{case.name}: FP kríženie {sorted(metrics['unexpected'])}"
    assert set(metrics["groups"].values()) == set(case.expect_groups), \
        f"{case.name}: skupiny {sorted(metrics['groups'].values())} != {sorted(case.expect_groups)}"
    assert metrics["provisional"] == 0, f"{case.name}: neoverená skupina nesmie byť provisional"
    if case.expect_ambiguous:
        assert metrics["ambiguous"], f"{case.name}: chýba diagnostika neistoty"
    # každé natívne ID práve raz v confirmed (skupina alebo singleton)
    seen = [mid for ev in resolution.confirmed for mid in ev.members]
    assert sorted(seen) == sorted(n.id for n in case.natives), case.name
    # orientácia presne podľa surových strán, každý člen skupiny
    for group in case.expect_groups:
        expected = _expected_orientation(case, group)
        members = next(ev for ev in resolution.confirmed
                       if len(ev.members) >= 2 and set(ev.members) == set(group))
        assert set(members.orient) == set(group), case.name
        assert {mid: members.orient[mid] for mid in group} == expected, case.name
    # singleton je sám sebe "same" a nič iné
    for ev in resolution.confirmed:
        if len(ev.members) == 1:
            assert ev.orient == {ev.members[0]: "same"}, case.name
    return metrics


# ---------------------------------------------------------------- evidence fixture

class Registry:
    """Dočasný register: overené scoped väzby a párové zákazy, snapshot read-only cesta."""

    def __init__(self, directory: Path):
        self.path = Path(directory) / "registry.sqlite3"
        self.store = MatchStore(path=str(self.path))

    def bind(self, items, valid_until: float | None = None) -> None:
        for b in items:
            self.store.record_verified_binding(
                b.kind, b.book, b.source, b.sport, b.native, b.canonical,
                provenance="test: explicit reviewer evidence", author="verified_identity_tests",
                confidence=1.0, valid_until=valid_until)

    def deny(self, pair_keys) -> None:
        for key in pair_keys:
            self.store.add_override("pair", key, "different", author="test", reason="gold negative")

    def snapshot(self, now: float | None = None):
        return evidence_snapshot(path=self.path, now=now)

    def close(self) -> None:
        self.store.close()


def _participant_bindings(natives):
    bindings = set()
    for n in natives:
        for observed, canonical in zip((n.home, n.away), n.keys()):
            names = observed.split("/") if n.sport != "soccer" else [observed]
            if len(names) == 2:
                people = (_exact(name) for name in names)
                bindings.update(Binding("participant", n.book, n.source, n.sport, p, p) for p in people)
            else:
                bindings.add(Binding("participant", n.book, n.source, n.sport, _exact(observed), canonical))
    return tuple(sorted(bindings, key=repr))


def _run_case(case: Case, now: float | None = None) -> dict:
    with tempfile.TemporaryDirectory(prefix="vi-case-") as td:
        reg = Registry(Path(td))
        try:
            reg.bind(case.bindings)
            reg.deny(case.denied)
            snap = reg.snapshot(now=now)
            assert snap.available
            overrides = {key: "different" for key in snap.denied}
            sources = [[_event(n, now or STALE) for n in case.natives if n.book == book]
                       for book in dict.fromkeys(n.book for n in case.natives)]
            res = matcher.resolve_verified(sources, evidence=snap, overrides=overrides)
            metrics = _check(case, res)
            if all(n.start is not None for n in case.natives):
                lg = _pairs({ev.canonical_id: tuple(sorted(ev.members))
                             for ev in matcher.merge_sources(sources)
                             if len(ev.members) > 1}.values())
                truth = _truth_pairs(case)
                metrics |= {"legacy_tp": len(lg & truth), "legacy_fp": len(lg - truth),
                            "legacy_fn": len(truth - lg)}
            else:
                metrics |= {"legacy_tp": None, "legacy_fp": None, "legacy_fn": None}
            # overenie: zdroje sa nemenia (matching nesmie mutovať vstup)
            assert {ev.id for src in sources for ev in src} == {n.id for n in case.natives}
            return metrics
        finally:
            reg.close()


def _case_corpus() -> list[Case]:
    t = 1795878000.0
    cases = []

    # 1. konkurenčné zápasy, prefixy: South Shields vs Southport v tej istej lige a čase
    cases.append(Case(
        "prefix_neighbours",
        (Native("FortunaSK", "p1", "Telford", "South Shields", t, "I:telford", league="6. Anglicko - sever",
                competition_id="ufo:tour:engn"),
         Native("NikeSK", "p1", "Oxford City", "Southport", t, "I:oxford", league="Anglicko VI. liga Sever",
                competition_id="engn")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "ufo:tour:engn", "eng-six-north"),
         Binding("competition", "NikeSK", "prematch", "soccer", "engn", "eng-six-north")),
        expect_ambiguous=True))

    # 2. dve súbežné zápasy tej istej ligy + správne prehodené strany
    cases.append(Case(
        "same_league_concurrent_swapped",
        (Native("FortunaSK", "c1", "Alpha", "Beta", t, "I:ab", league="L", competition_id="F"),
         Native("FortunaSK", "c2", "Gamma", "Delta", t, "I:cd", league="L", competition_id="F"),
         Native("NikeSK", "c1", "Delta", "Gamma", t, "I:cd", league="L", competition_id="N"),
         Native("NikeSK", "c2", "Beta", "Alpha", t, "I:ab", league="L", competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")) +
        _participant_bindings((
            Native("FortunaSK", "c1", "Alpha", "Beta", t, "I:ab"),
            Native("FortunaSK", "c2", "Gamma", "Delta", t, "I:cd"),
            Native("NikeSK", "c1", "Delta", "Gamma", t, "I:cd"),
            Native("NikeSK", "c2", "Beta", "Alpha", t, "I:ab"))),
        expect_groups=(("FortunaSK:c1", "NikeSK:c2"), ("FortunaSK:c2", "NikeSK:c1"))))

    # 3. alias: obe strany premapované = potvrdené; len jedna strana = nepotvrdené
    alias_natives = (
        Native("FortunaSK", "a1", "Manchester United", "Liverpool", t, "I:mun",
               side_keys=("canon:mun", "canon:liv"), league="L", competition_id="F"),
        Native("NikeSK", "a1", "Man Utd", "Liverpool", t, "I:mun",
               side_keys=("canon:mun", "canon:liv"), league="L", competition_id="N"))
    cases.append(Case(
        "alias_both_sides_verified",
        alias_natives,
        (Binding("participant", "FortunaSK", "prematch", "soccer", "manchester united", "canon:mun"),
         Binding("participant", "NikeSK", "prematch", "soccer", "man utd", "canon:mun"),
         Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")) +
        _participant_bindings(alias_natives),
        expect_groups=(("FortunaSK:a1", "NikeSK:a1"),)))
    cases.append(Case(
        "alias_one_sided_not_confirmed",
        alias_natives,
        (Binding("participant", "NikeSK", "prematch", "soccer", "man utd", "canon:mun"),
         Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        expect_ambiguous=True))

    # 4. zdieľaný dôveryhodný referenčný ID potvrdí; rozpor rovnakých mien zablokuje
    cases.append(Case(
        "trusted_ref_shared",
        (Native("FortunaSK", "r1", "Telford", "South Shields", t, "I:ts", league="A", competition_id="F",
                refs=(("sportradar", "42"),)),
         Native("NikeSK", "r1", "Telford", "South Shields", t, "I:ts", league="B", competition_id="N",
                refs=(("sportradar", "42"),))),
        (Binding("external", "FortunaSK", "prematch", "soccer", "sportradar", "sportradar"),
         Binding("external", "NikeSK", "prematch", "soccer", "sportradar", "sportradar")),
        expect_groups=(("FortunaSK:r1", "NikeSK:r1"),)))
    cases.append(Case(
        "ref_conflict_same_names",
        (Native("FortunaSK", "r2", "Telford", "South Shields", t, "I:ts", league="A", competition_id="F",
                refs=(("sportradar", "42"),)),
         Native("NikeSK", "r2", "Telford", "South Shields", t, "I:ts", league="B", competition_id="N",
                refs=(("sportradar", "43"),))),
        (Binding("external", "FortunaSK", "prematch", "soccer", "sportradar", "sportradar"),
         Binding("external", "NikeSK", "prematch", "soccer", "sportradar", "sportradar")),
        expect_ambiguous=True))
    # neočakávaný prúd sa nesmie spoľahnúť na vstavanú dôveru Sportradaru
    cases.append(Case(
        "unexpected_source_ref_not_trusted",
        (Native("FortunaSK", "r3", "Telford", "South Shields", t, "I:ts", competition_id="F",
                refs=(("sportradar", "42"),), source="rest"),
         Native("NikeSK", "r3", "Telford", "South Shields", t, "I:ts", competition_id="N",
                refs=(("sportradar", "42"),), source="rest")),
        expect_ambiguous=True))

    # 5. ten istý dôveryhodný ref pri dvoch rôznych inštanciách = veto všetkých
    cases.append(Case(
        "ref_cross_instance_veto",
        (Native("FortunaSK", "v1", "Telford", "South Shields", t, "I:ts", competition_id="F",
                refs=(("sportradar", "9"),)),
         Native("NikeSK", "v1", "Telford", "South Shields", t, "I:ts", competition_id="N",
                refs=(("sportradar", "9"),)),
         Native("NikeSK", "v2", "Oxford City", "Southport", t, "I:ox", competition_id="N",
                refs=(("sportradar", "9"),)),
         Native("Tipos", "v2", "Oxford City", "Southport", t, "I:ox", competition_id="T",
                refs=(("sportradar", "9"),))),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"),
         Binding("competition", "Tipos", "prematch", "soccer", "T", "L"),
         Binding("external", "FortunaSK", "prematch", "soccer", "sportradar", "sportradar"),
         Binding("external", "NikeSK", "prematch", "soccer", "sportradar", "sportradar")),
        expect_ambiguous=False))

    # 6. súťažná trieda: U19 / ženy sa nespoja so seniorom ani pri rovnakých menách
    cases.append(Case(
        "squad_class_u19",
        (Native("FortunaSK", "s1", "Arsenal", "Chelsea", t, "I:senior", league="Anglicko",
                competition_id="F"),
         Native("NikeSK", "s1", "Arsenal", "Chelsea", t, "I:u19", league="Anglicko U19",
                competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "eng"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "eng")),
        expect_ambiguous=True))
    cases.append(Case(
        "squad_women_in_league",
        (Native("FortunaSK", "w1", "Arsenal", "Chelsea", t, "I:senior", league="Anglicko",
                competition_id="F"),
         Native("NikeSK", "w1", "Arsenal", "Chelsea", t, "I:women", league="Anglicko, ženy",
                competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "eng"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "eng")),
        expect_ambiguous=True))
    # Trieda len v MENE (bez väzieb, zdieľaná auditovaná kotva `sportradar`): kľúč mena sa
    # nesmie vynechať ako skrytý konflikt voči seniorovi. Liga zámerne značku nemá.
    cases.append(Case(
        "squad_class_age_in_name",
        (Native("FortunaSK", "an1", "Arsenal U19", "Chelsea U19", t, "I:u19",
                refs=(("sportradar", "42"),)),
         Native("Tipos", "an2", "Arsenal", "Chelsea", t, "I:senior",
                refs=(("sportradar", "42"),)))))
    # Ovládací prípad k `squad_class_age_in_name`: rovnaká značka na oboch stranách sa spojí.
    cases.append(Case(
        "squad_class_age_in_name_control",
        (Native("FortunaSK", "ac1", "Arsenal U19", "Chelsea U19", t, "I:u19",
                refs=(("sportradar", "42"),)),
         Native("Tipos", "ac2", "Arsenal U19", "Chelsea U19", t, "I:u19",
                refs=(("sportradar", "42"),))),
        expect_groups=(("FortunaSK:ac1", "Tipos:ac2"),)))
    cases.append(Case(
        "squad_class_women_in_name",
        (Native("FortunaSK", "wn1", "Everton ž.", "Arsenal W", t, "I:women",
                refs=(("sportradar", "42"),)),
         Native("Tipos", "wn2", "Everton", "Arsenal", t, "I:senior",
                refs=(("sportradar", "42"),)))))
    # Ovládací prípad k `squad_class_women_in_name`: rovnaká značka na oboch stranách sa spojí.
    cases.append(Case(
        "squad_class_women_in_name_control",
        (Native("FortunaSK", "wc1", "Everton ž.", "Arsenal W", t, "I:women",
                refs=(("sportradar", "42"),)),
         Native("Tipos", "wc2", "Everton ž.", "Arsenal W", t, "I:women",
                refs=(("sportradar", "42"),))),
        expect_groups=(("FortunaSK:wc1", "Tipos:wc2"),)))

    # 7. tranzitívny reťaz: každý člen musí mať spoločný dôkaz, nielen dve hrany
    transitive = (
        Native("FortunaSK", "t1", "Alpha", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="F"),
        Native("NikeSK", "t1", "AFC Alpha", "Beta FC", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="N"),
        Native("Tipos", "t1", "Alpha United", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="T"))
    part = (Binding("participant", "FortunaSK", "prematch", "soccer", "alpha", "canon:a"),
            Binding("participant", "NikeSK", "prematch", "soccer", "afc alpha", "canon:a"),
            Binding("participant", "Tipos", "prematch", "soccer", "alpha united", "canon:a"),
            Binding("participant", "FortunaSK", "prematch", "soccer", "beta", "canon:b"),
            Binding("participant", "NikeSK", "prematch", "soccer", "beta fc", "canon:b"),
            Binding("participant", "Tipos", "prematch", "soccer", "beta", "canon:b"))
    cases.append(Case(
        "transitive_missing_third_evidence", transitive,
        part + (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
                Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        # Tipos nemá dôkaz: A,B s vlastnou spoločnou súťažou sú potvrdené spolu,
        # C ostáva singleton. Literálne očakávanie je nezávislé od resolvera.
        expect_groups=(("FortunaSK:t1", "NikeSK:t1"),),
        expect_ambiguous=True))
    cases.append(Case(
        "transitive_complete_cohort", transitive,
        part + (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
                Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"),
                Binding("competition", "Tipos", "prematch", "soccer", "T", "L")),
        expect_groups=(("FortunaSK:t1", "NikeSK:t1", "Tipos:t1"),)))

    # 8. nesúvisiaci tretí člen nesmie vstúpiť do existujúcej skupiny
    cases.append(Case(
        "unrelated_addition",
        (Native("FortunaSK", "u1", "Telford", "South Shields", t, "I:telford", competition_id="F"),
         Native("NikeSK", "u1", "Telford", "South Shields", t, "I:telford", competition_id="N"),
         Native("Tipos", "u2", "Telford United", "South Shields", t, "I:telford-united",
                competition_id="T")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"),
         Binding("competition", "Tipos", "prematch", "soccer", "T", "L")) +
        _participant_bindings((
            Native("FortunaSK", "u1", "Telford", "South Shields", t, "I:telford"),
            Native("NikeSK", "u1", "Telford", "South Shields", t, "I:telford"),
            Native("Tipos", "u2", "Telford United", "South Shields", t, "I:telford-united"))),
        expect_groups=(("FortunaSK:u1", "NikeSK:u1"),)))

    # 9. PRE a LIVE ten istý zápas sa nespoja; LIVE pozitívny/negatívny podľa skóre
    cases.append(Case(
        "pre_live_separation",
        (Native("FortunaSK", "g1", "Alpha", "Beta", t, "I:ab", competition_id="F"),
         Native("NikeSK", "g1", "Alpha", "Beta", t, "I:ab-live", competition_id="N", live=True,
                score="0:0")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        expect_ambiguous=False))
    cases.append(Case(
        "live_same_score_group",
        (Native("FortunaSK", "l1", "Alpha", "Beta", t, "I:ab", competition_id="F", live=True,
                score="1:0"),
         Native("NikeSK", "l1", "Alpha", "Beta", t, "I:ab", competition_id="N", live=True,
                score="1:0")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")) +
        _participant_bindings((
            Native("FortunaSK", "l1", "Alpha", "Beta", t, "I:ab"),
            Native("NikeSK", "l1", "Alpha", "Beta", t, "I:ab"))),
        expect_groups=(("FortunaSK:l1", "NikeSK:l1"),)))
    cases.append(Case(
        "live_same_score_different_participants",
        (Native("FortunaSK", "l2", "Alpha", "Beta", t, "I:ab", competition_id="F", live=True,
                score="1:0"),
         Native("NikeSK", "l2", "Gamma", "Delta", t, "I:cd", competition_id="N", live=True,
                score="1:0")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        expect_ambiguous=False))

    # 10. neznámy začiatok / chýbajúci identity_source = žiadne potvrdenie
    cases.append(Case(
        "unknown_start",
        (Native("FortunaSK", "x1", "Alpha", "Beta", None, "I:ab", competition_id="F"),
         Native("NikeSK", "x1", "Alpha", "Beta", None, "I:ab", competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        expect_ambiguous=False))
    cases.append(Case(
        "missing_identity_source",
        (Native("FortunaSK", "x2", "Alpha", "Beta", t, "I:ab", competition_id="F"),
         Native("NikeSK", "x2", "Alpha", "Beta", t, "I:ab", competition_id="N", source=None)),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        expect_ambiguous=False))

    # 11. presné mená + čas bez spoločného dôkazu = nepotvrdené (zámerná strata)
    cases.append(Case(
        "exact_names_without_context",
        (Native("FortunaSK", "n1", "Alpha", "Beta", t, "I:ab"),
         Native("NikeSK", "n1", "Alpha", "Beta", t, "I:ab")),
        expect_ambiguous=True))
    cases.append(Case(
        "homonyms_same_verified_competition",
        (Native("FortunaSK", "hn1", "Smith J.", "Brown J.", t, "I:atp1",
                sport="tennis", competition_id="F"),
         Native("NikeSK", "hn1", "Smith J.", "Brown J.", t, "I:atp2",
                sport="tennis", competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "tennis", "F", "same-atp"),
         Binding("competition", "NikeSK", "prematch", "tennis", "N", "same-atp")),
        expect_ambiguous=True))

    # 12. operátorský zákaz páru (different) prebije aj inak úplný dôkaz
    cases.append(Case(
        "operator_denied_pair",
        (Native("FortunaSK", "d1", "Alpha", "Beta", t, "I:ab", competition_id="F"),
         Native("NikeSK", "d1", "Alpha", "Beta", t, "I:ab", competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")) +
        _participant_bindings((
            Native("FortunaSK", "d1", "Alpha", "Beta", t, "I:ab"),
            Native("NikeSK", "d1", "Alpha", "Beta", t, "I:ab"))),
        denied=("FortunaSK:d1|NikeSK:d1",),
        expect_ambiguous=False))

    # 13. rezervy / B-tím / mládež: iná súťažná trieda než senior
    cases.append(Case(
        "reserves_b_team",
        (Native("FortunaSK", "b1", "Arsenal", "Chelsea", t, "I:senior", league="Anglicko",
                competition_id="F"),
         Native("NikeSK", "b1", "Arsenal B", "Chelsea", t, "I:reserves", league="Anglicko B",
                competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "eng"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "eng")),
        expect_ambiguous=True))

    # 14. transliterácia: bez overeného mapovania sa nepotvrdí (truth ostáva v metrike)
    translit = (
        Native("FortunaSK", "tr1", "Borussia Mönchengladbach", "Bayern", t, "I:bm",
               side_keys=("canon:bm", "canon:bayern"), competition_id="F"),
        Native("NikeSK", "tr1", "Borussia Monchengladbach", "Bayern", t, "I:bm",
               side_keys=("canon:bm", "canon:bayern"), competition_id="N"))
    cases.append(Case(
        "transliteration_without_mapping", translit,
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        expect_ambiguous=True))
    cases.append(Case(
        "transliteration_verified_mapping", translit,
        (Binding("participant", "FortunaSK", "prematch", "soccer", "borussia mönchengladbach", "canon:bm"),
         Binding("participant", "NikeSK", "prematch", "soccer", "borussia monchengladbach", "canon:bm"),
         Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")) +
        _participant_bindings(translit),
        expect_groups=(("FortunaSK:tr1", "NikeSK:tr1"),)))

    # 15. tenisová štvorhra: poradie dvojíc v mene sa normalizuje, celá dvojica musí sedieť
    cases.append(Case(
        "tennis_doubles_order",
        (Native("FortunaSK", "db1", "Krawietz K./Puetz T.", "Ram R./Salisbury J.", t, "I:doubles",
                side_keys=("pair:krawietz|puetz", "pair:ram|salisbury"),
                sport="tennis", competition_id="F"),
         Native("NikeSK", "db1", "Puetz T./Krawietz K.", "Salisbury J./Ram R.", t, "I:doubles",
                side_keys=("pair:krawietz|puetz", "pair:ram|salisbury"),
                sport="tennis", competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "tennis", "F", "atp-doubles"),
         Binding("competition", "NikeSK", "prematch", "tennis", "N", "atp-doubles")) +
        _participant_bindings((
            Native("FortunaSK", "db1", "Krawietz K./Puetz T.", "Ram R./Salisbury J.", t, "I:doubles",
                   sport="tennis"),
            Native("NikeSK", "db1", "Puetz T./Krawietz K.", "Salisbury J./Ram R.", t, "I:doubles",
                   sport="tennis"))),
        expect_groups=(("FortunaSK:db1", "NikeSK:db1"),)))

    # 16. opakované mená v iný deň = dve samostatné skupiny, nie jedna štvorčlenná
    day = 86400.0
    cases.append(Case(
        "repeat_same_names_other_day",
        (Native("FortunaSK", "d1", "Alpha", "Beta", t, "I:day1", competition_id="F"),
         Native("NikeSK", "d1", "Alpha", "Beta", t, "I:day1", competition_id="N"),
         Native("FortunaSK", "d2", "Alpha", "Beta", t + 2 * day, "I:day2", competition_id="F"),
         Native("NikeSK", "d2", "Alpha", "Beta", t + 2 * day, "I:day2", competition_id="N")),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")) +
        _participant_bindings((
            Native("FortunaSK", "d1", "Alpha", "Beta", t, "I:day1"),
            Native("NikeSK", "d1", "Alpha", "Beta", t, "I:day1"))),
        expect_groups=(("FortunaSK:d1", "NikeSK:d1"), ("FortunaSK:d2", "NikeSK:d2"))))

    # 17. nízka marža sama o sebe identitu nepotvrdí (cena nie je dôkaz zápasu)
    cases.append(Case(
        "low_margin_does_not_confirm",
        (Native("FortunaSK", "lm1", "Alpha", "Beta", t, "I:lm", competition_id="F",
                quotes=(("totals_2.5", "over", "over", 2.03), ("totals_2.5", "under", "under", 2.03))),
         Native("NikeSK", "lm1", "Alpha", "Beta", t, "I:lm", competition_id="N",
                quotes=(("totals_2.5", "over", "over", 2.03), ("totals_2.5", "under", "under", 2.03)))),
        expect_ambiguous=True))

    # 18. esport: diakritika/veľkosť písmen v mene je presná zhoda; iný tím nie
    cases.append(Case(
        "esports_exact_and_other_team",
        (Native("FortunaSK", "e1", "Natus Vincere", "Vitality", t, "I:navi",
                sport="esports", competition_id="F"),
         Native("NikeSK", "e1", "natus vincere", "Vitality", t, "I:navi",
                sport="esports", competition_id="N"),
         Native("Tipos", "e2", "Natus Vincere", "Team Vitality", t, "I:navi-other",
                sport="esports", competition_id="T")),
        (Binding("competition", "FortunaSK", "prematch", "esports", "F", "cs"),
         Binding("competition", "NikeSK", "prematch", "esports", "N", "cs"),
         Binding("competition", "Tipos", "prematch", "esports", "T", "cs")) +
        _participant_bindings((
            Native("FortunaSK", "e1", "Natus Vincere", "Vitality", t, "I:navi", sport="esports"),
            Native("NikeSK", "e1", "natus vincere", "Vitality", t, "I:navi", sport="esports"),
            Native("Tipos", "e2", "Natus Vincere", "Team Vitality", t, "I:navi-other", sport="esports"))),
        expect_groups=(("FortunaSK:e1", "NikeSK:e1"),)))
    # Titul esportu odvodený z LIGY (bez explicitného poľa, bez väzby na súťaž): totožné mená
    # aj inštancia, jediná premenná je titul. Nezhoda hier sa nesmie zlúčiť (inak tichý pár).
    cases.append(Case(
        "esport_title_cs2_vs_lck",
        (Native("FortunaSK", "el1", "Team Vitality", "G2", t, "I:cs", sport="esports",
                league="CS2", refs=(("sportradar", "42"),)),
         Native("Tipos", "el2", "Team Vitality", "G2", t, "I:lol", sport="esports",
                league="LCK", refs=(("sportradar", "42"),)))))
    # Ovládací prípad k `esport_title_cs2_vs_lck`: rovnaké hlavičky sa pri zhode titulu spoja.
    cases.append(Case(
        "esport_title_cs2_vs_counter_strike",
        (Native("FortunaSK", "el3", "Team Vitality", "G2", t, "I:cs2", sport="esports",
                league="CS2", refs=(("sportradar", "42"),)),
         Native("Tipos", "el4", "Team Vitality", "G2", t, "I:cs2", sport="esports",
                league="Counter-Strike", refs=(("sportradar", "42"),))),
        expect_groups=(("FortunaSK:el3", "Tipos:el4"),)))
    # Nejednoznačný titul (`identity.py:78-99`) je neutrálny, nie veto: skupina troch kníh
    # s neznámym zakladateľom musí prejsť, ale nesmie skryť CS/LoL rozpor dvoch ďalších členov.
    cases.append(Case(
        "esport_title_unknown_is_neutral",
        (Native("FortunaSK", "el5", "Team Vitality", "G2", t, "I:cs3", sport="esports",
                league="BLAST SLAM", refs=(("sportradar", "42"),)),
         Native("Tipos", "el6", "Team Vitality", "G2", t, "I:cs3", sport="esports",
                league="CS2", refs=(("sportradar", "42"),)),
         Native("NikeSK", "el7", "Team Vitality", "G2", t, "I:cs3", sport="esports",
                league="Counter-Strike", refs=(("nike-betradar", "42"),))),
        expect_groups=(("FortunaSK:el5", "NikeSK:el7", "Tipos:el6"),)))
    cases.append(Case(
        "esport_title_unknown_founder_conflict",
        (Native("FortunaSK", "el8", "Team Vitality", "G2", t, "I:cs4", sport="esports",
                league="BLAST SLAM", refs=(("sportradar", "42"),)),
         Native("Tipos", "el9", "Team Vitality", "G2", t, "I:cs4", sport="esports",
                league="CS2", refs=(("sportradar", "42"),)),
         Native("NikeSK", "el10", "Team Vitality", "G2", t, "I:lol4", sport="esports",
                league="LCK", refs=(("nike-betradar", "42"),)))))
    countries = (
        Native("FortunaSK", "py1", "Nacional", "River Plate", t, "PY:1", league="Paraguay Primera",
               source="browser-prematch", refs=(("sportradar", "42"),)),
        Native("Tipos", "uy1", "Nacional", "River Plate", t, "UY:1", league="Uruguay Primera",
               refs=(("sportradar", "42"),)))
    cases.append(Case("external_ref_conflicting_country", countries, _participant_bindings(countries)))

    repeats = (
        Native("FortunaSK", "repeat1", "Alpha", "Beta", t, "R:1", competition_id="F"),
        Native("FortunaSK", "repeat2", "Alpha", "Beta", t, "R:2", competition_id="F"),
        Native("NikeSK", "repeat2", "Alpha", "Beta", t, "R:2", competition_id="N"))
    cases.append(Case("competing_fixtures_same_start", repeats,
                      _participant_bindings(repeats) + (
                          Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
                          Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"))))
    return cases


# ---------------------------------------------------------------- incident replay

INCIDENT_TRUTH = {
    # natívne fixture ID -> (domáci, hostia, ručne overená inštancia) z REPORT.md/README.md
    "ufo:mtch:1y3-0be": ("Telford", "South Shields", "I:telford"),
    "ufo:mtch:1y3-0bb": ("Oxford City", "Southport", "I:oxford"),
    "1016241376": ("Telford", "South Shields", "I:telford"),
    "1016241373": ("Oxford City", "Southport", "I:oxford"),
}


def _load_incident() -> tuple[dict, dict, float]:
    import hashlib
    raw = FIXTURE.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == FIXTURE_SHA256, "incident fixture sa zmenil"
    data = json.loads(raw)
    batches = {b["bookmaker"]: b for b in data["batches"]}
    assert set(batches) == {"FortunaSK", "NikeSK"} and len(batches) == 2
    for batch in batches.values():
        for fx in batch["fixtures"]:
            home, away, _ = INCIDENT_TRUTH[fx["id"]]
            assert (fx["home"], fx["away"]) == (home, away), "fixture sa nezhoduje s dôkazom"
    return batches, data, float(data["at"])


def _incident_bindings(batches) -> tuple[Binding, ...]:
    """Dve nezávisle označené dvojice sú podklad pre testovací register, nie produkčný seed."""
    comp, participants = set(), set()
    for book, batch in batches.items():
        source = batch["source"]
        for fx in batch["fixtures"]:
            comp.add(Binding("competition", book, source, "soccer",
                             fx["competition_id"] or "name:" + _exact(fx["competition"]), "eng-six-north"))
            for name in INCIDENT_TRUTH[fx["id"]][:2]:
                participants.add(Binding("participant", book, source, "soccer", _exact(name), _exact(name)))
    return tuple(sorted(comp | participants, key=repr))


INCIDENT_BOOKS = ("FortunaSK", "NikeSK")
# ručne overené členstvo (REPORT.md), nezávislé od mapovania fid -> inštancia vyššie
INCIDENT_GROUPS = {
    "I:telford": ("FortunaSK:ufo:mtch:1y3-0be", "NikeSK:1016241376"),
    "I:oxford": ("FortunaSK:ufo:mtch:1y3-0bb", "NikeSK:1016241373"),
}
INCIDENT_PAIRS = frozenset(p for group in INCIDENT_GROUPS.values() for p in combinations(group, 2))


def _leg_refs(sb) -> set[str]:
    """Presná noha: Leg.quote nesie kurza, z ktorého tip vznikol – nie zhoda (kniha, cena)."""
    return {leg.quote.ref for leg in sb.legs}


def _incident_metrics(resolution, now) -> dict:
    groups = _groups(resolution)
    got = _pairs(groups.values())
    opportunities = arbitrage.find_surebets(
        resolution.confirmed, total_stake=100.0, min_profit=1.0, max_age_sec=360,
        round_to=1.0, now=now)
    cross = 0
    for sb in opportunities:
        refs = _leg_refs(sb)
        assert refs and all(r in INCIDENT_TRUTH for r in refs), f"noha bez natívneho pôvodu: {refs}"
        cross += len({INCIDENT_TRUTH[r][2] for r in refs}) != 1
    return {
        "groups": groups,
        "tp": len(got & INCIDENT_PAIRS), "fp": len(got - INCIDENT_PAIRS),
        "fn": len(INCIDENT_PAIRS - got),
        "opportunities": len(opportunities), "cross_opportunities": cross,
        "singles": sum(1 for ev in resolution.confirmed if len(ev.members) == 1),
        "ambiguous": sum(1 for d in resolution.decisions if d.get("outcome") == "ambiguous"),
    }


def incident_replay() -> dict:
    """Produkčný replay všetkých relevantných poradí: dve knihy × poradie zápasov × cena."""
    batches, _data, now = _load_incident()
    metrics = None
    for book_order in permutations(INCIDENT_BOOKS):
        for flips in product((False, True), repeat=len(INCIDENT_BOOKS)):
            reverse = dict(zip(INCIDENT_BOOKS, flips))
            with tempfile.TemporaryDirectory(prefix="vi-incident-") as td:
                reg = Registry(Path(td))
                try:
                    store = OddsStore(clock=lambda: now)
                    for book in book_order:
                        assert not store.apply(from_json(batches[book])).resync
                    by_book = {}
                    for book in INCIDENT_BOOKS:
                        events, report = bridge.export(store, book, False, now)
                        assert report.fixtures and report.events
                        for ev in events:
                            assert ev.identity_source == (book, batches[book]["source"]), \
                                f"bridge nezachoval identity_source: {ev.id} {ev.identity_source}"
                        by_book[book] = list(reversed(events)) if reverse[book] else events
                    sources = [by_book[book] for book in book_order]
                    reg.bind(_incident_bindings(batches))
                    snap = reg.snapshot(now=now)
                    memo = MatchMemo()
                    res = matcher.resolve_verified(sources, evidence=snap, memo=memo)
                    metrics = _incident_metrics(res, now)
                    assert not metrics["fp"], f"cross-page group {sorted(metrics['groups'].values())}"
                    assert set(metrics["groups"].values()) == set(INCIDENT_GROUPS.values()), metrics["groups"]
                    assert metrics["singles"] == 0 and metrics["fn"] == 0
                    assert not metrics["cross_opportunities"], "správna identita nesmie dať cross-tip"
                    assert all(ev.orient[mid] == "same" for ev in res.confirmed for mid in ev.members)
                    assert all(matcher.verify_event_group(ev, snap) for ev in res.confirmed
                               if len(ev.members) > 1)
                    warm = matcher.resolve_verified(sources, evidence=snap, memo=memo)
                    assert resolution_view(warm) == resolution_view(res)
                    assert memo.hits > 0
                    # zmena ceny a poradia kurzov, identita nezmenená: rovnaké skupiny
                    for ev in (ev for src in sources for ev in src):
                        for outcomes in ev.markets.values():
                            for quotes in outcomes.values():
                                quotes.reverse()
                                quotes[0].price = round(quotes[0].price + 0.01, 2)
                    changed = matcher.resolve_verified(sources, evidence=snap)
                    assert _groups(changed) == metrics["groups"]
                finally:
                    reg.close()
    return metrics or {}


def incident_legacy_baseline() -> dict:
    """Historic merge_sources na tom istom vstupe: smie krížiť, dnešná cesta nie."""
    batches, _data, now = _load_incident()
    wrong = correct = opportunities = 0
    for book_order in permutations(INCIDENT_BOOKS):
        for flips in product((False, True), repeat=len(INCIDENT_BOOKS)):
            reverse = dict(zip(INCIDENT_BOOKS, flips))
            with tempfile.TemporaryDirectory(prefix="vi-legacy-") as td:
                store = OddsStore(clock=lambda: now)
                for book in book_order:
                    assert not store.apply(from_json(batches[book])).resync
                by_book = {}
                for book in INCIDENT_BOOKS:
                    events = bridge.export(store, book, False, now)[0]
                    by_book[book] = list(reversed(events)) if reverse[book] else events
                merged = matcher.merge_sources([by_book[book] for book in book_order])
                groups = {ev.canonical_id: tuple(sorted(ev.members)) for ev in merged
                          if len(ev.members) > 1}
                for group in groups.values():
                    fp = _pairs([group]) - INCIDENT_PAIRS
                    wrong += bool(fp)
                    correct += not fp
                opportunities = max(opportunities, len(arbitrage.find_surebets(
                    merged, total_stake=100.0, min_profit=1.0, max_age_sec=360,
                    round_to=1.0, now=now)))
    return {"cross_groups": wrong, "correct_groups": correct, "opportunities": opportunities}

def incident_low_margin() -> dict:
    """Regresia zo správy: umelo nízka marža (1,12 %) nesmie vzkriesiť kríženie."""
    batches, _data, now = _load_incident()
    with tempfile.TemporaryDirectory(prefix="vi-lowmargin-") as td:
        reg = Registry(Path(td))
        try:
            store = OddsStore(clock=lambda: now)
            for book in INCIDENT_BOOKS:
                assert not store.apply(from_json(batches[book])).resync
            sources = [bridge.export(store, book, False, now)[0] for book in INCIDENT_BOOKS]
            # presne ako v dôkaze: Nike Oxford „away“ 2,616 -> cross h2h ~1,12 %
            nike_oxford = next(ev for ev in sources[1] if ev.id == "NikeSK:1016241373")
            quote = nike_oxford.markets["h2h"]["away"][0]
            assert quote.ref == "1016241373"
            quote.price = 2.616
            reg.bind(_incident_bindings(batches))
            snap = reg.snapshot(now=now)
            res = matcher.resolve_verified(sources, evidence=snap)
            metrics = _incident_metrics(res, now)
            assert not metrics["fp"] and metrics["groups"] == _groups(res)
            assert set(metrics["groups"].values()) == set(INCIDENT_GROUPS.values())
            assert metrics["opportunities"] == 0 and metrics["cross_opportunities"] == 0
            merged = matcher.merge_sources(sources)
            legacy = arbitrage.find_surebets(merged, total_stake=100.0, min_profit=1.0,
                                             max_age_sec=360, round_to=0.01, now=now)
            cross = [sb for sb in legacy
                     if len({INCIDENT_TRUTH[leg.quote.ref][2] for leg in sb.legs}) != 1]
            assert cross, "legacy baseline má pri nízkej marži stále krížiť"
            low = min(sb.profit_pct for sb in cross)      # práve syntetická 1,12 % noha
            assert 1.0 <= low <= 1.3, sorted(sb.profit_pct for sb in cross)
            return {"legacy_low_margin_cross_tips": len(cross), "legacy_profit": round(low, 2)}
        finally:
            reg.close()


def duplicate_source_events() -> dict:
    """To isté natívne ID dvakrát v jednom zdroji sa nesmie stať členom dvakrát."""
    t = 1795878000.0
    natives = (Native("FortunaSK", "dup", "Alpha", "Beta", t, "I:ab", competition_id="F"),
               Native("NikeSK", "dup", "Alpha", "Beta", t, "I:ab", competition_id="N"))
    with tempfile.TemporaryDirectory(prefix="vi-dup-") as td:
        reg = Registry(Path(td))
        try:
            reg.bind((Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
                      Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")))
            f, n = _event(natives[0]), _event(natives[1])
            res = matcher.resolve_verified([[f], [n, n]], evidence=reg.snapshot(now=STALE))
            pairs = _pairs(_groups(res).values())
            assert pairs <= {("FortunaSK:dup", "NikeSK:dup")}, pairs
            for ev in res.confirmed:
                assert len(set(ev.members)) == len(ev.members) and len(ev.orient) == len(ev.members)
            return {"groups": len(_groups(res))}
        finally:
            reg.close()


def doubles_derivation_guards() -> None:
    """Dvojice: pár vs dvojhra, zdieľaný hráč vo vlastných stranách a pár s väzbou na ID.

    Plain derivácia (`identity.py:596`, `:598`, `:553`) musí také hlavičky odmietnuť, aby sa
    nepotvrdil pár s neúplnou alebo protirečivou zostavou. Ovládací prípad: dve rôzne dvojice
    dôkaz majú – bez neho by boli všetky tri negatíva splnené aj pri prázdnej derivácii.
    """
    t = 1795878000.0
    with tempfile.TemporaryDirectory(prefix="vi-doubles-") as td:
        reg = Registry(Path(td))
        try:
            reg.bind((Binding("participant_id", "FortunaSK", "prematch", "tennis", "pid-1", "canon:krawietz"),
                      Binding("participant_id", "FortunaSK", "prematch", "tennis", "pid-2", "canon:diaz")))
            snap = reg.snapshot(now=t)
            assert snap.available

            def evidence(name, home, away, pids=None):
                return identity.fixture_evidence(
                    _event(Native("FortunaSK", name, home, away, t, f"I:{name}", sport="tennis",
                                  participant_ids=pids)), snap)

            assert evidence("d1", "Krawietz K.", "Diaz / Perez") is None, "pár vs dvojhra (:596)"
            assert evidence("d2", "Novak / Dvorak", "Dvorak / Perez") is None, "zdieľaný hráč (:598)"
            assert evidence("d3", "Krawietz K. / Puetz T.", "Diaz / Perez",
                            ("pid-1", "pid-2")) is None, "pár s participant_id (:553)"
            assert evidence("d4", "Novak / Dvorak", "Perez / Diaz") is not None, "dve dvojice dôkaz majú"
        finally:
            reg.close()


# ---------------------------------------------------------------- store evidence lifecycle

def evidence_lifecycle() -> dict:
    t = 1795878000.0
    natives = (Native("FortunaSK", "e1", "Alpha", "Beta", t, "I:ab", competition_id="F"),
               Native("NikeSK", "e1", "Alpha", "Beta", t, "I:ab", competition_id="N"))
    comp = (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
            Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"))
    sources = [[_event(n) for n in natives if n.book == book] for book in ("FortunaSK", "NikeSK")]
    out = {}
    with tempfile.TemporaryDirectory(prefix="vi-store-") as td:
        missing = evidence_snapshot(path=Path(td) / "nope.sqlite3", now=t)
        assert not missing.available and not missing.records and not missing.denied
        assert not _groups(matcher.resolve_verified(sources, evidence=missing))
        reg = Registry(Path(td))
        reg.bind(comp)
        reg.bind(_participant_bindings(natives))
        first = reg.snapshot(now=t)
        assert first.available and len(first.records) == 6
        assert first.revision == reg.snapshot(now=t).revision      # ten istý DB a čas = rovnaká revízia
        res = matcher.resolve_verified(sources, evidence=first)
        assert set(_groups(res).values()) == {("FortunaSK:e1", "NikeSK:e1")}
        assert all(r.active for r in first.records)
        # reštart + delta (nové viazanie) nezávisle od procesu
        reg.close()
        reg = Registry(Path(td))         # nový MatchStore nad tým istým súborom
        restarted = reg.snapshot(now=t)
        assert restarted.records == first.records and restarted.revision == first.revision
        assert set(_groups(matcher.resolve_verified(sources, evidence=restarted)).values()) == {
            ("FortunaSK:e1", "NikeSK:e1")}
        # delta: nové overené viazanie mení snapshot a revíziu, staré objekty ostávajú nemenné
        reg.bind((Binding("external", "NikeSK", "prematch", "soccer", "sportradar", "sportradar"),))
        delta = reg.snapshot(now=t)
        assert len(delta.records) == 7 and delta.revision != first.revision
        assert len(first.records) == 6
        # expirácia podľa now: riadok ostáva, lookup vráti tombstone -> nič sa nepotvrdí
        reg.bind((Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),),
                 valid_until=t + 60)
        expired = reg.snapshot(now=t + 120)
        assert len(expired.records) == 7 and not all(r.active for r in expired.records)
        assert expired.revision != delta.revision          # prechod cez valid_until mení revíziu
        assert not _groups(matcher.resolve_verified(sources, evidence=expired))
        # zákaz páru: snapshot.denied -> overrides podľa kľúčov
        reg.deny(("FortunaSK:e1|NikeSK:e1",))
        denied = reg.snapshot(now=t)
        assert denied.denied == frozenset({"FortunaSK:e1|NikeSK:e1"})
        assert denied.revision != expired.revision
        overrides = {key: "different" for key in denied.denied}
        res = matcher.resolve_verified(sources, evidence=denied, overrides=overrides)
        assert not _groups(res)
        assert any(d.get("outcome") == "distinct" for d in res.decisions)
        reg.close()
        # poškodený register = fail closed, nič sa nepotvrdí
        bad = Path(td) / "bad.sqlite3"
        bad.write_bytes(b"toto nie je sqlite")
        corrupt = evidence_snapshot(path=bad, now=t)
        assert not corrupt.available and not corrupt.records
        assert not _groups(matcher.resolve_verified(sources, evidence=corrupt))
        out = {"records": len(first.records), "denied": len(denied.denied)}
    return out


def memo_identity_stability() -> dict:
    """Cena/poradie nezmení skupiny, zmena štartu alebo členstva áno; memo warm=cold."""
    t = 1795878000.0
    case = Case(
        "memo",
        (Native("FortunaSK", "m1", "Alpha", "Beta", t, "I:ab", competition_id="F",
                quotes=(("totals_2.5", "over", "over", 2.03), ("totals_2.5", "under", "under", 2.03))),
         Native("NikeSK", "m1", "Alpha", "Beta", t, "I:ab", competition_id="N",
                quotes=(("totals_2.5", "over", "over", 2.03), ("totals_2.5", "under", "under", 2.03)))),
        (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
         Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")),
        expect_groups=(("FortunaSK:m1", "NikeSK:m1"),))
    with tempfile.TemporaryDirectory(prefix="vi-memo-") as td:
        reg = Registry(Path(td))
        reg.bind(case.bindings)
        reg.bind(_participant_bindings(case.natives))
        snap = reg.snapshot(now=STALE)
        sources = [[_event(n) for n in case.natives if n.book == book] for book in ("FortunaSK", "NikeSK")]
        memo = MatchMemo()
        cold = matcher.resolve_verified(sources, evidence=snap, memo=memo)
        _check(case, cold)
        warm = matcher.resolve_verified(sources, evidence=snap, memo=memo)
        assert resolution_view(warm) == resolution_view(cold) and memo.hits > 0
        # cena + poradie kurzov, identita nezmenená
        for ev in (ev for src in sources for ev in src):
            for quotes in ev.markets.values():
                for qs in quotes.values():
                    qs.reverse()
                    qs[0].price = 2.5
        assert _groups(matcher.resolve_verified(sources, evidence=snap, memo=memo)) == _groups(cold)
        # strata člena a zmena štartu = prepočet, žiadne staré spojenie
        removed = [src for src in sources]
        removed[1] = []
        assert not _groups(matcher.resolve_verified(removed, evidence=snap, memo=memo))
        sources[1][0].start = datetime.fromtimestamp(t + 1, tz=timezone.utc)
        assert not _groups(matcher.resolve_verified(sources, evidence=snap, memo=memo))
        # h2h 1 % príležitosť vzniká len na potvrdenej identite
        reg.close()
    return {"cold_groups": len(_groups(cold))}


def memo_header_transitions() -> None:
    """Rovnaké objekty a ID, zmena jedného vstupu dôkazu v oboch smeroch."""
    from zoneinfo import ZoneInfo

    snap = EvidenceSnapshot(STALE, True, (), frozenset())
    local = datetime(2030, 10, 27, 2, 30, tzinfo=ZoneInfo("Europe/Bratislava"))
    assert local.timestamp() != local.replace(fold=1).timestamp()

    def event(book, *, anchored=True):
        return Event(f"{book}:cup", "esports", "Series", "Coral Falcons", "Silver Pines", local,
                     start_real=True, esport_game="cs", refs={"sportradar": "853331"} if anchored else {},
                     identity_source=(book, "prematch"))

    changes = (
        ("start_real", True, False, "identity_anchor_conflict"),
        ("start", local, local.replace(fold=1), "identity_anchor_conflict"),
        ("esport_game", "cs", "lol", "identity_insufficient_or_competing"),
        ("identity_conflict", False, True, "identity_anchor_conflict"),
    )
    # Rovnaké podmienky platia pre Scanner s návrhmi aj Inspector bez nich.
    proposals = (None, lambda **kw: None)
    for (field, valid, invalid, reason), propose in product(changes, proposals):
        left, right = event("FortunaSK"), event("Tipos")
        sources = [[left], [right]]
        memo = MatchMemo()
        for value, joined in ((valid, True), (invalid, False), (valid, True)):
            setattr(right, field, value)
            full = matcher.resolve_verified(sources, evidence=snap, propose=propose)
            if joined:
                group, = full.confirmed
                assert group.members == [left.id, right.id] and matcher.verify_event_group(group, snap)
            else:
                assert [g.members for g in full.confirmed] == [[left.id], [right.id]]
                assert [d["reasons"] for d in full.decisions] == [[reason]]
            for _ in range(2):
                cached = matcher.resolve_verified(sources, evidence=snap, memo=memo, propose=propose)
                assert resolution_view(cached) == resolution_view(full), (field, joined, bool(propose))

    # Námietku môže priniesť aj člen bez kotvy, ktorý vo výslednom dôkaze vôbec nie je.
    for propose in proposals:
        left, right, peer = event("FortunaSK"), event("Tipos"), event("NikeSK", anchored=False)
        memo = MatchMemo()
        cohort = [[left], [right], [peer]]
        for game in ("cs", "lol", "cs"):
            peer.esport_game = game
            full = matcher.resolve_verified(cohort, evidence=snap, propose=propose)
            assert list(_groups(full).values()) == ([(left.id, right.id)] if game == "cs" else [])
            cached = matcher.resolve_verified(cohort, evidence=snap, memo=memo, propose=propose)
            assert resolution_view(cached) == resolution_view(full)


def memo_proposals() -> None:
    """Prehratie plánu nesmie stratiť zápis návrhu ani znovu použiť staré kurzy."""
    from dataclasses import replace
    from unittest.mock import patch
    from .match_store import EvidenceRecord

    def event(book, n):
        ev = Event(f"{book}:{n}", "soccer", "Cup", f"North {n}", f"South {n}",
                   datetime.fromtimestamp(STALE + 60 * n, timezone.utc), start_real=True,
                   identity_source=(book, "prematch"), refs={"sportradar": str(810000 + n)})
        ev.add_quote("h2h", "home", Quote(book, 2.))
        return ev

    a, b = sources = [[event(book, n) for n in range(3)] for book in ("FortunaSK", "Tipos")]
    b[2].home, b[2].away = b[2].away, b[2].home
    records = (EvidenceRecord("competition", "Tipos", "prematch", "soccer", "name:cup", "cup",
                              1., "test", "test", STALE, None, None, True),
               EvidenceRecord("participant", "Tipos", "prematch", "soccer", "north 1", "one",
                              1., "test", "test", STALE, None, None, True))
    snap = EvidenceSnapshot(STALE, True, records, frozenset())
    memo = MatchMemo()

    def compare(inputs, registry=snap, **opts):
        wanted, got = [], []
        full = matcher.resolve_verified(inputs, evidence=registry, propose=lambda **kw: wanted.append(kw), **opts)
        cached = matcher.resolve_verified(inputs, evidence=registry, memo=memo, propose=lambda **kw: got.append(kw), **opts)
        assert got == wanted
        assert resolution_view(cached) == resolution_view(full)
        for g, ref in zip(cached.confirmed, full.confirmed):
            assert g.identity_proof == ref.identity_proof and g.registry_revision == ref.registry_revision
            if g.identity_proof:
                assert all(ev is ref.identity_proof.native[mid] for mid, ev in g.identity_proof.native.items())
        return cached, got

    cold, calls = compare(sources)
    assert [kw["kind"] for kw in calls] == ["competition", "participant", "competition"]
    calls[0]["evidence"]["native_events"].clear()
    cold.decisions[0]["reasons"].clear()
    a[2] = replace(a[2], markets={"h2h": {"home": [Quote("FortunaSK", 3.)]}})
    with patch.object(matcher, "_verified_candidates", wraps=matcher._verified_candidates) as build:
        warm, _ = compare(sources)
        assert build.call_count == 1, "unchanged headers rebuilt the candidate index"
    assert next(g for g in warm.confirmed if g.id == a[2].id).orient[b[2].id] == "swapped"
    warm.decisions[0]["members"].clear()
    warm.decisions[0]["reasons"].clear()
    warm.decisions[0]["outcome"] = "changed"
    compare(sources)
    # Zápis môže zlyhať. Chyba musí prejsť rovnako ako pri plnom výpočte a
    # ďalší cyklus musí znovu ponúknuť úplný zoznam.
    def reject(**kw):
        raise OSError("proposal")

    try:
        matcher.resolve_verified(sources, evidence=snap, memo=memo, propose=reject)
    except OSError as exc:
        assert str(exc) == "proposal"
    else:
        raise AssertionError("proposal callback was skipped")
    compare(sources)
    matcher.resolve_verified(sources, evidence=snap, memo=memo)
    compare(sources)
    compare(sources[::-1])
    denied = f"{a[0].id}|{b[0].id}"
    for opts in (dict(overrides={denied: "different"}), dict(anchor_bridge=True), dict(spelling=False)):
        compare(sources, **opts)
        compare(sources, **opts)
    for registry in (EvidenceSnapshot(STALE, True, records, frozenset({denied})),
                     EvidenceSnapshot(STALE, False, (), frozenset()),
                     EvidenceSnapshot(STALE, True, (replace(records[0], active=False),), frozenset()), snap):
        compare(sources, registry)
        compare(sources, registry)
    dup = [*sources, [replace(b[0], home="Conflict", refs=b[0].refs.copy())]]
    with patch.object(matcher, "_verified_candidates", wraps=matcher._verified_candidates) as build:
        for _ in range(2):
            result, calls = compare(dup)
            assert all(b[0].id not in g.members for g in result.confirmed)
            assert [kw["kind"] for kw in calls] == ["participant", "competition"]
        assert build.call_count == 3  # dva plné výpočty a iba jedno zostavenie plánu
        dup[-1][0].refs["sportradar"] = b[2].refs["sportradar"]
        result, calls = compare(dup)
        assert build.call_count == 5 and not any(len(g.members) > 1 for g in result.confirmed)
        assert [kw["kind"] for kw in calls] == ["participant"]
        compare(dup)
        compare(sources)

    # Samotný návrh môže držať starú kotvu, aj keď nevznikla overená skupina.
    import gc
    import weakref
    memo = MatchMemo()
    # Prázdny scope zdieľa LRU s predchádzajúcimi volaniami zachytenými cez wraps.
    derive = snap.bindings("FortunaSK", "prematch", "soccer").derive
    derive.cache_clear()
    compare([[a[1]], [b[1]]])
    retired = weakref.ref(memo._ev_sigs[a[1].id][1].anchors)
    derive.cache_clear()
    assert retired() is not None
    for _ in range(2):
        compare([[a[0]], [b[0], b[0]]], registry=EvidenceSnapshot(STALE, True, (), frozenset()))
    gc.collect()
    assert retired() is None, "duplicitné ID ponechalo predchádzajúci plán návrhov"


def opportunity_identity_control() -> dict:
    """Nezávislý orákulum príležitostí: rovnaké ceny, identita rozhoduje o pokrytí."""
    t = 1795878000.0
    quotes = (("totals_2.5", "over", "over", 2.03), ("totals_2.5", "under", "under", 2.03))
    natives = (Native("FortunaSK", "o1", "Alpha", "Beta", t, "I:ab", competition_id="F", quotes=quotes),
               Native("NikeSK", "o1", "Alpha", "Beta", t, "I:ab", competition_id="N", quotes=quotes))
    sources = [[_event(n) for n in natives if n.book == book] for book in ("FortunaSK", "NikeSK")]
    with tempfile.TemporaryDirectory(prefix="vi-opportunity-") as td:
        reg = Registry(Path(td))
        try:
            bare = reg.snapshot(now=STALE)
            none = matcher.resolve_verified(sources, evidence=bare)
            assert not _groups(none)
            assert not arbitrage.find_surebets(none.confirmed, 100.0, 1.0, max_age_sec=360,
                                               round_to=1.0, now=STALE)
            reg.bind((Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
                      Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")))
            reg.bind(_participant_bindings(natives))
            verified = matcher.resolve_verified(sources, evidence=reg.snapshot(now=STALE))
            found = arbitrage.find_surebets(verified.confirmed, 100.0, 1.0, max_age_sec=360,
                                            round_to=1.0, now=STALE)
            assert len(found) == 1 and found[0].profit_pct >= 1.0
            g = _groups(verified)
            legs = {(leg.bookmaker, leg.quote.ref) for leg in found[0].legs}
            by_native = {(n.book, n.fixture): n.instance for n in natives}
            cross = sum(1 for leg in found[0].legs
                        if by_native[(leg.bookmaker, leg.quote.ref)] != "I:ab")
            assert {ref for _, ref in legs} == {"o1"} and cross == 0 and len(g) == 1
            return {"labelled": 1, "confirmed": 1, "cross_legs": cross}
        finally:
            reg.close()


def r19_subset_identity_soundness_regressions() -> None:
    """Regresie R19 Lean-audit divergencií medzi `resolve_verified` a `cohort_compatible`:
    - A1: fx vs legacy konflikt relatívnej orientácie bez outsiderov (`other_inst == []`);
    - A2: vnútorný dual-legacy-group konflikt schválenej dávky bez outsiderov (`other_inst == []`);
    - B1/B1b: 2-hop zakázaný pár na sekundárnej kotve (odlišná aj rovnaká inštancia);
    - B2: 2-hop 2-znakové nesúvisiace mená ("XX"/"YY") na sekundárnej kotve;
    - B3/B3b: 2-hop tá istá stávkovka s odlišnou veľkosťou písmen ("MonacoBetSK" vs "monacobetsk")."""
    from dataclasses import replace as _replace
    from .identity_r13_fragility_tests import (
        NOW as _NOW,
        T_SABADELL as _T,
        _entry as _fx_entry,
        _ev as _fx_ev,
        _fx_entries,
        _r13_dataset,
        _registry as _fx_registry,
        _resolve as _fx_resolve,
        _tips_general,
        _tips_group,
    )
    from .match_store import import_verified_bindings

    def _fx_only(res):
        return [
            g for g in res.confirmed
            if g.identity_proof is not None and g.identity_proof.fixture_scoped and len(g.members) >= 2
        ]

    # A1: fx vs legacy orientation conflict with zero outsiders (other_inst == [])
    tips_a1 = _fx_ev("TipsportSK", "9201", "Alpha", "Beta", _T, league="L", comp="1", pids=("p1", "p2"))
    fort_a1 = _fx_ev("FortunaSK", "fa1", "Alpha", "Beta", _T, league="L", comp="f", refs={"sportradar": "701"})
    nike_a1 = _fx_ev("NikeSK", "na1", "Alpha", "Beta", _T, league="L", comp="n", refs={"nike-betradar": "701"})
    entries_a1 = (
        _tips_general(tips_a1, "CH", "CA", "CC")
        + _fx_entries(tips_a1, "CH", "CA", "CC", "rq_reg_a1")
        + _fx_entries(fort_a1, "CH", "CA", "CC", "rq_reg_a1")
        + _fx_entries(nike_a1, "CA", "CH", "CC", "rq_reg_a1")
    )
    with tempfile.TemporaryDirectory(prefix="vi-r19-a1-") as td:
        p = Path(td) / "registry.sqlite3"
        MatchStore(path=str(p)).close()
        import_verified_bindings(p, entries_a1, author="test")
        snap_a1 = evidence_snapshot(path=p, now=_NOW)
        g2 = _tips_group(_fx_resolve([tips_a1, fort_a1], snap_a1), "TipsportSK:9201")
        assert g2 is not None and g2.identity_proof is not None and g2.identity_proof.fixture_scoped
        assert not _fx_only(_fx_resolve([tips_a1, fort_a1, nike_a1], snap_a1))
        assert not matcher.cohort_compatible(g2, snap_a1, [tips_a1, fort_a1, nike_a1])

    # A2: internal dual-legacy-group conflict with zero outsiders (other_inst == [])
    grp_a2 = {
        "proposal": "rq_reg_a2",
        "canon": ("Alpha Club", "Beta Club", "Test League"),
        "approved": {
            "TipsportSK": _fx_ev("TipsportSK", "9202", "Alpha", "Beta", _T, league="L", comp="1", pids=("p1", "p2")),
            "FortunaSK": _fx_ev("FortunaSK", "fa2", "Alpha", "Beta", _T, league="L", comp="f", refs={"sportradar": "702"}),
            "NikeSK": _fx_ev("NikeSK", "na2", "Alpha", "Beta", _T, league="L", comp="n", refs={"nike-betradar": "702"}),
            "Tipos": _fx_ev("Tipos", "ta2", "Alpha FC", "Beta FC", _T, league="L", comp="t", refs={"sportradar": "702"}),
            "Stake": _fx_ev("Stake", "sa2", "Alpha FC", "Beta FC", _T, league="L", comp="s", refs={"stake-betradar": "702"}),
        },
        "rotated_monaco": None,
        "extra": [],
    }
    with _fx_registry({"a2": grp_a2}) as (snap_a2, _):
        evs4 = [grp_a2["approved"][b] for b in ("TipsportSK", "FortunaSK", "NikeSK", "Tipos")]
        evs5 = list(grp_a2["approved"].values())
        g4 = _tips_group(_fx_resolve(evs4, snap_a2), "TipsportSK:9202")
        assert g4 is not None and g4.identity_proof is not None and g4.identity_proof.fixture_scoped
        assert not _fx_only(_fx_resolve(evs5, snap_a2))
        assert not matcher.cohort_compatible(g4, snap_a2, evs5)

    # B1/B1b, B2, B3/B3b: 2-hop secondary anchor conflicts must fail closed in BOTH resolve_verified & cohort_compatible
    ds = _r13_dataset()
    sab = ds["sabadell"]
    untouched = [e for b, e in sab["approved"].items() if b not in ("Synottip", "MonacoBetSK")]
    rot_2hop = _replace(sab["rotated_monaco"], refs={"sportradar": "72477708", "ext-ns": "99"})
    ext_other = [
        _fx_entry("external", "MonacoBetSK", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
        _fx_entry("external", "OtherBook", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
    ]
    for tag, home, away in (("diff_inst", "Sabadell CF", "Las Palmas UD"), ("same_inst", "Sabadell", "Las Palmas")):
        other = _fx_ev("OtherBook", f"ob_{tag}", home, away, _T, league="2. Spain", comp="O1", refs={"ext-ns": "99"})
        den = "|".join(sorted((rot_2hop.id, other.id)))
        with _fx_registry({"sabadell": sab}, extra_entries=ext_other, denied=[den]) as (snap, _):
            g_base = _tips_group(_fx_resolve(untouched, snap), "TipsportSK:8325360")
            assert g_base is not None
            assert not _fx_only(_fx_resolve(untouched + [rot_2hop, other], snap)), f"B1 {tag}"
            assert not matcher.cohort_compatible(g_base, snap, untouched + [rot_2hop, other]), f"B1 {tag}"

    short_2hop = _fx_ev("OtherBook", "ob_short", "XX", "YY", _T, league="2. Spain", comp="O2", refs={"ext-ns": "99"})
    with _fx_registry({"sabadell": sab}, extra_entries=ext_other) as (snap, _):
        g_base = _tips_group(_fx_resolve(untouched, snap), "TipsportSK:8325360")
        assert g_base is not None
        assert not _fx_only(_fx_resolve(untouched + [rot_2hop, short_2hop], snap)), "B2"
        assert not matcher.cohort_compatible(g_base, snap, untouched + [rot_2hop, short_2hop]), "B2"

    ext_case = [
        _fx_entry("external", "MonacoBetSK", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
        _fx_entry("external", "monacobetsk", "prematch", "soccer", "ext-ns:99", "canon_ext_99"),
    ]
    for tag, home, away in (("diff_inst", "Sabadell CF", "Las Palmas"), ("same_inst", "Sabadell", "Las Palmas")):
        same_book = _fx_ev("monacobetsk", f"513809_{tag}", home, away, _T,
                           league="2. Spain", comp="2529486", refs={"ext-ns": "99"})
        with _fx_registry({"sabadell": sab}, extra_entries=ext_case) as (snap, _):
            g_base = _tips_group(_fx_resolve(untouched, snap), "TipsportSK:8325360")
            assert g_base is not None
            assert not _fx_only(_fx_resolve(untouched + [rot_2hop, same_book], snap)), f"B3 {tag}"
            assert not matcher.cohort_compatible(g_base, snap, untouched + [rot_2hop, same_book]), f"B3 {tag}"


# ---------------------------------------------------------------- normalization invariance

INVARIANCE_SEED = 20261230
_INVARIANCE_START = 1_765_000_000.0
_INVARIANCE_ANCHOR = "74000001"


def _invariance_natives() -> tuple[Native, ...]:
    """Ten istý zápas v troch zápisoch (plný názov, holý názov, klubová skratka) na jednej kotve."""
    return (
        Native("FortunaSK", "inv-f", "Arsenal FC", "Chelsea FC", _INVARIANCE_START, f"sr:{_INVARIANCE_ANCHOR}",
               refs=(("sportradar", _INVARIANCE_ANCHOR),)),
        Native("NikeSK", "inv-n", "Arsenal", "Chelsea", _INVARIANCE_START + 60, f"sr:{_INVARIANCE_ANCHOR}",
               refs=(("nike-betradar", _INVARIANCE_ANCHOR),)),
        Native("Synottip", "inv-s", "FC Arsenal", "FC Chelsea", _INVARIANCE_START, f"sr:{_INVARIANCE_ANCHOR}",
               refs=(("synottip-statistics", _INVARIANCE_ANCHOR),)),
    )


def normalization_invariance() -> None:
    """Overená identita nesmie závisieť od zápisu mien ani od poradia zdrojov (fixný seed 20261230).

    Tri zápisy toho istého zápasu na jednej audítovanej kotve sú jedna skupina s orientáciou
    „same“ bez ohľadu na poradie zdrojov a zápasov v dávke; poradie sa ťahá z pevného seedu.
    Ovládacie (nie ekvivalentné) prípady zostávajú oddelené: iná kotva, chýbajúca kotva
    a dt > 900 s, ktoré sa nikdy nesmú spojiť automaticky.
    """
    empty = EvidenceSnapshot(0.0, True, (), frozenset())
    natives = _invariance_natives()
    books = tuple(dict.fromkeys(n.book for n in natives))
    want = [tuple(sorted(n.id for n in natives))]

    def groups(resolution) -> list[tuple[str, ...]]:
        return sorted(tuple(sorted(ev.members)) for ev in resolution.confirmed)

    def orients(resolution) -> dict[str, str]:
        return {mid: rel for ev in resolution.confirmed for mid, rel in ev.orient.items()}

    rng = random.Random(INVARIANCE_SEED)
    first = None
    for trial in range(9):
        sources = [[_event(n) for n in natives if n.book == book] for book in books]
        if trial:
            rng.shuffle(sources)
            for source in sources:
                rng.shuffle(source)
        res = matcher.resolve_verified(sources, evidence=empty, anchor_bridge=True)
        assert groups(res) == want, f"poradie (seed {INVARIANCE_SEED}, beh {trial}) zmenilo skupiny: {groups(res)}"
        assert not res.provisional, f"zápis mien nesmie skončiť provizórne: {res.provisional}"
        if first is None:
            first = orients(res)
        else:
            assert orients(res) == first, f"orientácia sa zmenila poradím: {orients(res)} != {first}"
    [group] = res.confirmed
    assert group.identity_proof is not None and group.identity_proof.anchor_bridge is True
    assert group.identity_proof.anchor_dt_sec == 60.0

    def apart(label: str, pair: tuple[Native, Native]) -> None:
        res = matcher.resolve_verified([[_event(n) for n in pair]], evidence=empty, anchor_bridge=True)
        assert groups(res) == sorted((n.id,) for n in pair), f"{label}: nesmie sa spojiť {groups(res)}"
        assert not res.provisional, label

    fortuna = natives[0]
    apart("iná audítovaná kotva", (fortuna, Native(
        "NikeSK", "inv-x", "Arsenal", "Chelsea", _INVARIANCE_START, None,
        refs=(("nike-betradar", "74000009"),))))
    apart("chýbajúca kotva", (Native("FortunaSK", "inv-p1", "Arsenal FC", "Chelsea FC", _INVARIANCE_START, None),
                              Native("NikeSK", "inv-p2", "Arsenal", "Chelsea", _INVARIANCE_START, None)))
    apart("dt > 900 s", (fortuna, Native(
        "NikeSK", "inv-late", "Arsenal", "Chelsea", _INVARIANCE_START + 1000, None,
        refs=(("nike-betradar", _INVARIANCE_ANCHOR),))))


# ---------------------------------------------------------------- runner

def run() -> None:
    cases = _case_corpus()
    metrics = [_run_case(case) for case in cases]
    incident_replay()
    legacy = incident_legacy_baseline()
    assert legacy["cross_groups"] > 0, "legacy baseline má reprodukovať kríženie"
    assert legacy["opportunities"] > 0, "legacy má vyprodukovať aspoň jeden cross-tip"
    evidence_lifecycle()
    low = incident_low_margin()
    duplicate_source_events()
    doubles_derivation_guards()
    memo_identity_stability()
    memo_header_transitions()
    memo_proposals()
    control = opportunity_identity_control()
    r19_subset_identity_soundness_regressions()
    normalization_invariance()
    from .identity_resolver_tests import run as run_identity_resolver
    run_identity_resolver()
    fp = sum(m["fp"] for m in metrics)
    fn = sum(m["fn"] for m in metrics)
    fn_expected = sum(m["fn_expected"] for m in metrics)
    tp = sum(m["tp"] for m in metrics)
    ltp = sum(m["legacy_tp"] or 0 for m in metrics)
    lfp = sum(m["legacy_fp"] or 0 for m in metrics)
    lfn = sum(m["legacy_fn"] or 0 for m in metrics)
    deliberate = sum(m["deliberate"] for m in metrics)
    truth_total = sum(m["tp"] + m["deliberate"] for m in metrics)
    ambiguous = sum(m["ambiguous"] for m in metrics) + sum(m["provisional"] for m in metrics)
    print(f"verified identity: cases={len(cases)} new[TP={tp} FP={fp} FN={fn} "
          f"FN_expected={fn_expected} deliberate_unverified={deliberate} coverage={tp}/{truth_total}] "
          f"legacy[TP={ltp} FP={lfp} FN={lfn}] ambiguous={ambiguous} "
          f"opportunities={control['confirmed']}/{control['labelled']} "
          f"incident_legacy_cross_groups={legacy['cross_groups']} "
          f"incident_legacy_cross_tips={legacy['opportunities']} "
          f"incident_low_margin={low['legacy_low_margin_cross_tips']}@{low['legacy_profit']}%")


if __name__ == "__main__":
    run()
