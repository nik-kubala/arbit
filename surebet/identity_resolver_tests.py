"""Samostatné regresie resolvera: čiastočná kohorta, konfliktné dôkazy, nutné mená.

Očakávania sú literálne a nezávislé od resolvera: dvojica A,B je potvrdená len vtedy,
keď obaja majú vlastný spoločný dôkaz; člen bez dôkazu ostáva singleton, ale jeho
tvrdenia sa nesmú stratiť. Beží offline (dočasný register, žiadna sieť).
"""
from __future__ import annotations

import tempfile
from dataclasses import replace
from pathlib import Path

from . import identity, matcher
from .matcher import EventIdentityProof
from .models import Event
from .verified_identity_tests import Binding, Native, Registry, STALE, _event, _groups, _participant_bindings


def _resolve(natives, bindings, now=STALE):
    with tempfile.TemporaryDirectory(prefix="identity-resolver-") as td:
        reg = Registry(Path(td))
        try:
            reg.bind(bindings)
            snap = reg.snapshot(now=now)
            assert snap.available
            sources = [[_event(n, now) for n in natives if n.book == book]
                       for book in dict.fromkeys(n.book for n in natives)]
            res = matcher.resolve_verified(sources, evidence=snap, overrides={k: "different" for k in snap.denied})
            return res, snap
        finally:
            reg.close()


def _transitive():
    t = STALE
    natives = (
        Native("FortunaSK", "t1", "Alpha", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="F"),
        Native("NikeSK", "t1", "AFC Alpha", "Beta FC", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="N"),
        Native("Tipos", "t1", "Alpha United", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="T"))
    return natives, _participant_bindings(natives)


def partial_cohort_only_evidenced_pair() -> None:
    """A,B majú spoločnú súťaž L; C nemá dôkaz -> A,B áno, C singleton."""
    t = STALE
    natives, part = _transitive()
    bindings = part + (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
                       Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"))
    res, snap = _resolve(natives, bindings)
    groups = _groups(res)
    assert list(groups.values()) == [("FortunaSK:t1", "NikeSK:t1")], groups
    # C ostáva samostatný a nie je potichu priradený
    assert any(ev.members == ["Tipos:t1"] for ev in res.confirmed)
    assert any("identity_partial_cohort_unverified_member" in d["reasons"] for d in res.decisions)
    group = next(ev for ev in res.confirmed if len(ev.members) > 1)
    assert matcher.verify_event_group(group, snap)
    # Živé kandidáty v rovnakom čase: potvrdená dvojica ostáva, C je len kandidát.
    candidates = [_event(n) for n in natives]
    assert matcher.cohort_compatible(group, snap, candidates)
    # Podvrhnutý dôkaz s členom bez contexts sa nesmie autorizovať.
    c_ev, c_sig = candidates[2], identity.fixture_evidence(candidates[2], snap)
    assert c_sig is not None and not c_sig.contexts
    forged = matcher._copy(group)
    forged.members = sorted(group.members + ["Tipos:t1"])
    forged.orient["Tipos:t1"] = "same"
    forged.identity_proof = EventIdentityProof({**group.identity_proof.native, "Tipos:t1": c_ev},
                                               {**group.identity_proof.signatures, "Tipos:t1": c_sig},
                                               group.identity_proof.instance, group.identity_proof.contexts)
    assert not matcher.verify_event_group(forged, snap)
    assert not matcher.cohort_compatible(forged, snap, candidates)


def conflicting_third_evidence_blocks() -> None:
    """A,B súťaž X; C overená súťaž Y -> explicitný konflikt, žiadna skupina."""
    natives, part = _transitive()
    bindings = part + (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "X"),
                       Binding("competition", "NikeSK", "prematch", "soccer", "N", "X"),
                       Binding("competition", "Tipos", "prematch", "soccer", "T", "Y"))
    res, _ = _resolve(natives, bindings)
    assert not _groups(res)
    reasons = [d for d in res.decisions if set(d["members"]) == {"FortunaSK:t1", "NikeSK:t1", "Tipos:t1"}]
    assert any("identity_insufficient_or_competing" in d["reasons"] for d in reasons)


def same_book_blank_member_blocks() -> None:
    """Druhý zápas tej istej knihy v tej istej inštancii = konkurencia, nie výnimka."""
    t = STALE
    natives = (
        Native("FortunaSK", "s1", "Alpha", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="F"),
        Native("NikeSK", "s1", "AFC Alpha", "Beta FC", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="N"),
        Native("FortunaSK", "s2", "Alpha", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b")))
    bindings = _participant_bindings(natives) + (
        Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
        Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"))
    res, _ = _resolve(natives, bindings)
    assert not _groups(res)


def blank_member_ref_conflict_blocks() -> None:
    """Člen bez dôkazu so sporovým menným priestorom blokuje, nie je vynechaný."""
    t = STALE
    natives = (
        Native("FortunaSK", "c1", "Alpha", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="F", refs=(("sportradar", "1"),)),
        Native("NikeSK", "c1", "AFC Alpha", "Beta FC", t, "I:ab", side_keys=("canon:a", "canon:b"),
               competition_id="N", refs=(("sportradar", "1"),)),
        Native("Tipos", "c1", "Alpha United", "Beta", t, "I:ab", side_keys=("canon:a", "canon:b"),
               refs=(("sportradar", "2"),)))
    bindings = _participant_bindings(natives) + (
        Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
        Binding("competition", "NikeSK", "prematch", "soccer", "N", "L"))
    res, _ = _resolve(natives, bindings)
    assert not _groups(res)


def candidate_names_are_complete_inverse() -> None:
    """Mapped strana vráti všetky natívne mená, ktoré registrovaná väzba mapuje na canonical."""
    t = STALE
    ev = _event(Native("BookA", "n1", "Alfa FC", "Beta", t, "I:ab"))
    with tempfile.TemporaryDirectory(prefix="identity-names-") as td:
        reg = Registry(Path(td))
        try:
            reg.bind((Binding("participant", "BookA", "prematch", "soccer", "alfa fc", "club:alfa"),
                      Binding("participant", "BookB", "prematch", "soccer", "atletico alfa", "club:alfa")))
            snap = reg.snapshot(now=STALE)
            sig = identity.fixture_evidence(ev, snap)
            assert sig is not None
            names = set(identity.candidate_names(sig, snap))
            assert names == {("participant", "alfa fc"), ("participant", "atletico alfa")}, names
        finally:
            reg.close()
    # Nezamapované meno vracia presný natívny kľúč, nie fuzzy token.
    ev2 = _event(Native("BookA", "n2", "Gamma", "Beta", t, "I:ab"))
    with tempfile.TemporaryDirectory(prefix="identity-names-") as td:
        reg = Registry(Path(td))
        try:
            snap = reg.snapshot(now=STALE)
            sig = identity.fixture_evidence(ev2, snap)
            assert sig is not None
            assert identity.candidate_names(sig, snap) == (("participant", "gamma"),)
        finally:
            reg.close()


def start_shift_with_shared_anchor_is_not_joined() -> None:
    """Tá istá kotva a mená, ale iný výkop: dve inštancie, nikdy jedna skupina."""
    t = STALE
    natives = (
        Native("FortunaSK", "a1", "Alpha", "Beta", t, "I:early", refs=(("sportradar", "42"),)),
        Native("Tipos", "a2", "Alpha", "Beta", t + 60, "I:late", refs=(("sportradar", "42"),)))
    res, _ = _resolve(natives, ())
    assert not _groups(res)
    assert any("identity_anchor_conflict" in d["reasons"] for d in res.decisions)


def historical_lens_slash() -> None:
    # Hlavičky zo snímky 7. 12. 2026: Niké uviedlo ö, nie ø.
    t = 1796846400.0
    fortuna = Native("FortunaSK", "ufo:mtch:1ye-00f", "Lens", "B.Glimt", t, None,
                     league="Liga Majstrov", refs=(("sportradar", "74166082"),))
    nike = Native("NikeSK", "1017909572", "Lens", "Bodö/Glimt", t, None,
                  league="Liga majstrov", refs=(("nike-betradar", "74166082"),))
    res, snap = _resolve((fortuna, nike), ())
    sig = identity.fixture_evidence(_event(nike), snap)
    assert sig is not None and [side for side, _ in sig.sides] == [("name", "lens"), ("name", "bodö/glimt")]
    assert identity.participant_kind(nike.home, nike.away, nike.sport) == "team"
    assert not _groups(res)  # spoločná kotva nedokazuje skratku B.Glimt
    assert any("identity_anchor_unverified_names" in d["reasons"] for d in res.decisions)


def football_club_orientation() -> None:
    f = Native("FortunaSK", "club1", "Bodø/Glimt", "Drochtersen/Assel", STALE, None,
               refs=(("sportradar", "42"),))
    n = Native("NikeSK", "club2", f.away, f.home, STALE, None, refs=(("nike-betradar", "42"),))
    for home, away, orientation in ((f.home, f.away, "same"), (f.away, f.home, "swapped")):
        res, snap = _resolve((f, replace(n, home=home, away=away)), ())
        group, = (g for g in res.confirmed if len(g.members) == 2)
        assert group.orient == {f.id: "same", n.id: orientation}
        assert matcher.verify_event_group(group, snap)
    # Poradie častí mena klubu nie je zameniteľné ako poradie hráčov.
    res, _ = _resolve((f, replace(n, away="Glimt/Bodø")), ())
    assert not _groups(res)


def doubles_partner_identity() -> None:
    for sport in ("tennis", "tabletennis", "badminton"):
        f = Native("FortunaSK", "db1", "Novak / Dvorak", "Perez / Diaz", STALE, None,
                   sport=sport, refs=(("sportradar", "42"),))
        n = Native("NikeSK", "db2", "Diaz / Perez", "Dvorak / Novak", STALE, None,
                   sport=sport, refs=(("nike-betradar", "42"),))
        res, _ = _resolve((f, n), ())
        group, = (g for g in res.confirmed if len(g.members) == 2)
        assert group.orient[n.id] == "swapped", sport
        res, _ = _resolve((f, replace(n, away="Dvorak / Klein")), ())
        assert not _groups(res), sport


def swap_sides_swaps_participant_ids() -> None:
    ev = Event("B:1", "soccer", "L", "Alpha", "Beta", datetime_now(), participant_ids=("id-home", "id-away"))
    matcher._swap_sides(ev)
    assert ev.home == "Beta" and ev.away == "Alpha"
    assert ev.participant_ids == ("id-away", "id-home")


def datetime_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def run() -> None:
    partial_cohort_only_evidenced_pair()
    conflicting_third_evidence_blocks()
    same_book_blank_member_blocks()
    blank_member_ref_conflict_blocks()
    candidate_names_are_complete_inverse()
    start_shift_with_shared_anchor_is_not_joined()
    historical_lens_slash()
    football_club_orientation()
    doubles_partner_identity()
    swap_sides_swaps_participant_ids()
    print("identity resolver tests: partial cohort, explicit conflicts, candidate names OK")


if __name__ == "__main__":
    run()
